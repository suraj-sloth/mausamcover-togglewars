#!/usr/bin/env bash
# Creates everything MausamCover needs in Flagsmith, with the Flagsmith CLI (v2+).
#   flagsmith login
#   flagsmith init --project <project> --environment <environment client-side key>
#   ./scripts/setup_flagsmith.sh            # creates flags, metrics and the experiment (does not start it)
#   ./scripts/setup_flagsmith.sh start <experiment id>
#   ./scripts/setup_flagsmith.sh results <experiment id>
#   ./scripts/setup_flagsmith.sh complete <experiment id> control|variant|disable   # end it, choose what to serve
# Requires the environment to have a warehouse connected (Flagsmith Cloud: managed warehouse).
set -euo pipefail
ENV_KEY=$(flagsmith config --json | jq -r '.environment.value // .environment // empty')
[ -n "$ENV_KEY" ] || { echo "run 'flagsmith init' first"; exit 1; }
api() { flagsmith api "$@"; }

case "${1:-create}" in
create)
  # 1. Experiment flag: control = policy terms, variant "story" = bad-evening story. Every variant needs a key.
  flagsmith feature create quote_style --value control --enabled \
    --description "A/B: how the quote is told. control=policy terms, story=bad-evening story" || true
  flagsmith feature variant add quote_style --value story --key story --weight 0 || true
  FLAG_ID=$(flagsmith feature get quote_style --json | jq -r '.id')
  VAR_ID=$(flagsmith feature get quote_style --json | jq -r '.variants[] | select(.key=="story") | .id')

  # 2. Supporting flags (rollout, kill switches, live pricing config)
  flagsmith feature create basis_gap_cover --description "Layer 2 cover, pilot-mela segment" || true
  flagsmith feature create voice_intake --enabled --description "kill switch: Sarvam voice notes" || true
  flagsmith feature create voice_reply --description "Sarvam text-to-speech reply" || true
  flagsmith feature create rain_threshold_mm --value 15 --enabled || true
  flagsmith feature create market_loading --value 1.25 --enabled || true

  # 3. Metrics (event names must match the code exactly)
  mk() { echo "{\"name\":\"$1\",\"aggregation\":\"occurrence\",\"direction\":\"$2\",\"definition\":{\"version\":1,\"event\":\"$1\"}}" \
         | api "api/v1/environments/$ENV_KEY/experiment-metrics/" -X POST --input - | jq -r '.id'; }
  # Reuse a metric if it already exists (a second experiment on the same flag shares them).
  metric() { id=$(api "api/v1/environments/$ENV_KEY/experiment-metrics/" | jq -r --arg n "$1" '(.results // .)[] | select(.name==$n) | .id' | head -1)
             [ -n "$id" ] && echo "$id" || mk "$1" "$2"; }
  M_ACCEPT=$(metric quote_accepted up); M_PAID=$(metric premium_paid up); M_ASK=$(metric asked_clarification down)

  # 4. Experiment: 100% of identities enrolled, 50/50 split. Not started yet. (Only one experiment per flag can
  #    run at a time: complete the previous one first.)
  cat <<JSON | api "api/v1/environments/$ENV_KEY/experiments/" -X POST --input - | jq '{id, name, status}'
{"feature": $FLAG_ID, "name": "v2 · Quote framing: bad-day story vs policy terms (mela, street food, farm)",
 "hypothesis": "People in informal work (festive mela stall owners, street-food vendors, farmers at harvest) who see the same rain-cover offer told as the bad day they already fear accept it more often than those shown the policy terms (trigger mm, window, payout, premium), without asking for clarification more often. Same price, cover and numbers in both arms; business type is an identity trait.",
 "metrics": [{"metric": $M_ACCEPT, "expected_direction": "increase"},
             {"metric": $M_PAID, "expected_direction": "increase"},
             {"metric": $M_ASK, "expected_direction": "decrease"}],
 "experiment_rollout": {"enabled": true, "rollout_percentage": 100,
   "feature_state_value": {"type": "string", "value": "control"},
   "multivariate_feature_state_values": [{"multivariate_feature_option": $VAR_ID, "percentage_allocation": 50}]}}
JSON
  ;;
start)   api "api/v1/environments/$ENV_KEY/experiments/$2/start/" -X POST | jq '{id, status}' ;;
results) api "api/v1/environments/$ENV_KEY/experiments/$2/results/refresh/" -X POST >/dev/null || true
         api "api/v1/environments/$ENV_KEY/experiments/$2/results/" ;;
complete) echo "{\"rollout_decision\":\"$3\"}" | api "api/v1/environments/$ENV_KEY/experiments/$2/complete/" -X POST --input - \
           | jq '{id, status, rollout_decision}' ;;
esac
