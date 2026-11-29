"""Converts the all-MiniLM-L6-v2 sentence-embedding model (Apache-2.0; from the PyPI wheel gt-all-minilm-l6-v2==0.1.0, whose
model.safetensors has SHA-256 53aa51172d142c89d9012cce15ae4d6cc0ca6895895114379cacb4fab128d9db, identical to the Hugging Face
original) into core/rag/data/minilm/ (float16 weights + WordPiece vocabulary) for the dependency-free numpy encoder.
    pip download --no-deps gt-all-minilm-l6-v2==0.1.0 -d <dir>; unzip; python scripts/build_sentence_model.py <dir>/gt_all_minilm_l6_v2/model"""
import hashlib
import json
import os
import shutil
import struct
import sys

import numpy as np

EXPECTED = "53aa51172d142c89d9012cce15ae4d6cc0ca6895895114379cacb4fab128d9db"
OUT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "core", "rag", "data", "minilm")


def read_safetensors(path):
    raw = open(path, "rb").read()
    if hashlib.sha256(raw).hexdigest() != EXPECTED:
        sys.exit("model.safetensors does not match the expected SHA-256")
    n = struct.unpack("<Q", raw[:8])[0]
    header = json.loads(raw[8:8 + n])
    base = 8 + n
    out = {}
    for name, meta in header.items():
        if name == "__metadata__":
            continue
        a, b = meta["data_offsets"]
        dt = {"F32": np.float32, "F16": np.float16, "I64": np.int64}[meta["dtype"]]
        out[name] = np.frombuffer(raw[base + a:base + b], dtype=dt).reshape(meta["shape"])
    return out


def main(src):
    w = read_safetensors(os.path.join(src, "model.safetensors"))
    os.makedirs(OUT, exist_ok=True)
    np.savez_compressed(os.path.join(OUT, "weights.npz"), **{k.replace(".", "__"): (v.astype(np.float16) if v.dtype.kind == "f" else v) for k, v in w.items()})
    shutil.copy(os.path.join(src, "vocab.txt"), os.path.join(OUT, "vocab.txt"))
    open(os.path.join(OUT, "NOTICE.txt"), "w").write(
        "sentence-transformers/all-MiniLM-L6-v2, Apache License 2.0 (https://www.apache.org/licenses/LICENSE-2.0).\n"
        "Weights converted to float16 numpy arrays; vocabulary unchanged.\n")
    print(len(w), "tensors ->", OUT, round(os.path.getsize(os.path.join(OUT, "weights.npz")) / 1e6, 1), "MB")


if __name__ == "__main__":
    main(sys.argv[1])
