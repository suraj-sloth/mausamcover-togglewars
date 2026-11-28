"""Compile contracts/MausamMarket.sol -> contracts/MausamMarket.json (abi + bytecode), so the server needs no solc.

  uv run --with py-solc-x python scripts/build_contract.py
"""
import json
from pathlib import Path

import solcx

ROOT = Path(__file__).resolve().parent.parent
VERSION = "0.8.24"
solcx.install_solc(VERSION)
src = (ROOT / "contracts" / "MausamMarket.sol").read_text()
out = solcx.compile_source(src, output_values=["abi", "bin"], solc_version=VERSION, optimize=True, optimize_runs=200)
art = next(v for k, v in out.items() if k.endswith(":MausamMarket"))
(ROOT / "contracts" / "MausamMarket.json").write_text(json.dumps({"solc": VERSION, "abi": art["abi"], "bytecode": art["bin"]}))
print("wrote contracts/MausamMarket.json,", len(art["bin"]) // 2, "bytes")
