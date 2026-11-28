// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

/// @title MausamMarket: play-money binary prediction markets on rain, for a hackathon demo on a testnet.
/// @notice Credits are play money with no value. Prices come from a constant-product market maker (the
///         fixed-product design used by Gnosis/Omen): YES price = noPool / (yesPool + noPool), so YES + NO = 1.
///         One winning share pays 1 credit after resolution. Units: 1 credit = 1e6.
/// @dev Custodial: people trade through the operator (the app server pays gas), identified by
///      bytes32 user = keccak256(app identity). The contract still enforces every balance, price and payout,
///      and every trade is a public transaction.
contract MausamMarket {
    uint256 public constant ONE = 1e6;
    uint256 public constant GRANT = 1000 * ONE; // free play credits per new user

    enum Outcome { Open, Yes, No, Invalid }

    struct Market {
        string question;
        string rules;      // how it resolves (data source, place, window, threshold)
        uint64 closeTime;  // no trading at or after this time
        uint256 yesPool;
        uint256 noPool;
        uint256 volume;    // credits traded
        Outcome outcome;
        string resolutionNote;
    }

    address public operator;
    Market[] private _markets;
    mapping(bytes32 => uint256) public balanceOf;
    mapping(bytes32 => bool) public granted;
    mapping(uint256 => mapping(bytes32 => uint256)) public yesShares;
    mapping(uint256 => mapping(bytes32 => uint256)) public noShares;
    mapping(uint256 => mapping(bytes32 => bool)) public redeemed;

    event MarketCreated(uint256 indexed id, string question, uint64 closeTime, uint256 liquidity, uint256 yesPriceE6);
    event Granted(bytes32 indexed user, uint256 amount);
    event Trade(uint256 indexed id, bytes32 indexed user, bool yes, bool buy, uint256 credits, uint256 shares,
                uint256 yesPriceE6);
    event Resolved(uint256 indexed id, Outcome outcome, string note);
    event Redeemed(uint256 indexed id, bytes32 indexed user, uint256 payout);

    bytes32 public constant HOUSE = keccak256("house"); // holds the shares left over when seeding uneven odds

    modifier onlyOperator() {
        require(msg.sender == operator, "operator only");
        _;
    }

    constructor() {
        operator = msg.sender;
    }

    // ---------------------------------------------------------------- views

    function marketCount() external view returns (uint256) {
        return _markets.length;
    }

    function getMarket(uint256 id) external view returns (Market memory) {
        return _markets[id];
    }

    function yesPrice(uint256 id) public view returns (uint256) {
        Market storage m = _markets[id];
        return (m.noPool * ONE) / (m.yesPool + m.noPool);
    }

    /// Shares received for spending `credits` on one side.
    function quoteBuy(uint256 id, bool yes, uint256 credits) public view returns (uint256) {
        Market storage m = _markets[id];
        (uint256 buyPool, uint256 otherPool) = yes ? (m.yesPool, m.noPool) : (m.noPool, m.yesPool);
        uint256 k = buyPool * otherPool;
        // mint `credits` complete sets into the pool, then take out shares so the product stays k
        uint256 newBuyPool = _ceilDiv(k, otherPool + credits);
        return buyPool + credits - newBuyPool;
    }

    /// Credits received for selling `shares` of one side.
    function quoteSell(uint256 id, bool yes, uint256 shares) public view returns (uint256) {
        Market storage m = _markets[id];
        (uint256 y, uint256 n) = yes ? (m.yesPool, m.noPool) : (m.noPool, m.yesPool);
        // add `shares` to the pool, then burn r complete sets: (y + shares - r) * (n - r) = y * n
        uint256 b = y + shares + n;
        uint256 c = (y + shares) * n - y * n;
        uint256 r = (b - _sqrt(b * b - 4 * c) + 1) / 2;
        return r > 0 ? r - 1 : 0; // round down in the market's favour
    }

    // ---------------------------------------------------------------- operator: markets

    /// Seeds `liquidity` credits of complete sets at the starting YES probability `yesPriceE6` (1e6 = 100%).
    function createMarket(string calldata question, string calldata rules, uint64 closeTime, uint256 liquidity,
                          uint256 yesPriceE6) external onlyOperator returns (uint256 id) {
        require(closeTime > block.timestamp, "close in past");
        require(yesPriceE6 >= ONE / 100 && yesPriceE6 <= ONE - ONE / 100, "price 1%..99%");
        require(liquidity >= 10 * ONE, "liquidity");
        uint256 yesPool = liquidity;
        uint256 noPool = liquidity;
        id = _markets.length;
        // price = noPool / (yesPool + noPool); the side with fewer shares in the pool goes to the house
        if (yesPriceE6 < ONE / 2) {
            noPool = (liquidity * yesPriceE6) / (ONE - yesPriceE6);
            noShares[id][HOUSE] = liquidity - noPool;
        } else if (yesPriceE6 > ONE / 2) {
            yesPool = (liquidity * (ONE - yesPriceE6)) / yesPriceE6;
            yesShares[id][HOUSE] = liquidity - yesPool;
        }
        _markets.push(Market(question, rules, closeTime, yesPool, noPool, 0, Outcome.Open, ""));
        emit MarketCreated(id, question, closeTime, liquidity, yesPrice(id));
    }

    function resolve(uint256 id, Outcome outcome, string calldata note) external onlyOperator {
        Market storage m = _markets[id];
        require(m.outcome == Outcome.Open, "already resolved");
        require(block.timestamp >= m.closeTime, "not closed");
        require(outcome != Outcome.Open, "bad outcome");
        m.outcome = outcome;
        m.resolutionNote = note;
        emit Resolved(id, outcome, note);
    }

    // ---------------------------------------------------------------- operator: trades on behalf of users

    function buy(uint256 id, bytes32 user, bool yes, uint256 credits, uint256 minShares)
        external onlyOperator returns (uint256 shares)
    {
        Market storage m = _open(id);
        _grantOnce(user);
        require(credits > 0 && balanceOf[user] >= credits, "not enough credits");
        shares = quoteBuy(id, yes, credits);
        require(shares >= minShares, "price moved");
        balanceOf[user] -= credits;
        if (yes) {
            m.noPool += credits;
            m.yesPool = m.yesPool + credits - shares;
            yesShares[id][user] += shares;
        } else {
            m.yesPool += credits;
            m.noPool = m.noPool + credits - shares;
            noShares[id][user] += shares;
        }
        m.volume += credits;
        emit Trade(id, user, yes, true, credits, shares, yesPrice(id));
    }

    function sell(uint256 id, bytes32 user, bool yes, uint256 shares, uint256 minCredits)
        external onlyOperator returns (uint256 credits)
    {
        Market storage m = _open(id);
        mapping(bytes32 => uint256) storage held = yes ? yesShares[id] : noShares[id];
        require(shares > 0 && held[user] >= shares, "not enough shares");
        credits = quoteSell(id, yes, shares);
        require(credits >= minCredits && credits > 0, "price moved");
        held[user] -= shares;
        if (yes) {
            m.yesPool = m.yesPool + shares - credits;
            m.noPool -= credits;
        } else {
            m.noPool = m.noPool + shares - credits;
            m.yesPool -= credits;
        }
        balanceOf[user] += credits;
        m.volume += credits;
        emit Trade(id, user, yes, false, credits, shares, yesPrice(id));
    }

    /// After resolution: winning shares pay 1 credit each; Invalid refunds at the last traded price.
    function redeem(uint256 id, bytes32 user) external onlyOperator returns (uint256 payout) {
        Market storage m = _markets[id];
        require(m.outcome != Outcome.Open, "not resolved");
        require(!redeemed[id][user], "already redeemed");
        redeemed[id][user] = true;
        uint256 y = yesShares[id][user];
        uint256 n = noShares[id][user];
        if (m.outcome == Outcome.Yes) payout = y;
        else if (m.outcome == Outcome.No) payout = n;
        else {
            uint256 p = yesPrice(id);
            payout = (y * p + n * (ONE - p)) / ONE;
        }
        balanceOf[user] += payout;
        emit Redeemed(id, user, payout);
    }

    /// Hands the operator role to another address (e.g. a rotated server key).
    function setOperator(address next) external onlyOperator {
        require(next != address(0), "zero");
        operator = next;
    }

    // ---------------------------------------------------------------- internal

    function _open(uint256 id) private view returns (Market storage m) {
        m = _markets[id];
        require(m.outcome == Outcome.Open && block.timestamp < m.closeTime, "market closed");
    }

    function _grantOnce(bytes32 user) private {
        if (!granted[user]) {
            granted[user] = true;
            balanceOf[user] += GRANT;
            emit Granted(user, GRANT);
        }
    }

    function _ceilDiv(uint256 a, uint256 b) private pure returns (uint256) {
        return a == 0 ? 0 : (a - 1) / b + 1;
    }

    function _sqrt(uint256 x) private pure returns (uint256 z) {
        if (x == 0) return 0;
        z = x;
        uint256 y = (x + 1) / 2;
        while (y < z) {
            z = y;
            y = (x / y + y) / 2;
        }
    }
}
