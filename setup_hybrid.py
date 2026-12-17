"""One-time, explicit installation of the local multilingual search model."""
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import sysconfig
from urllib.request import urlopen

HOME = Path.home() / ".local/share/tech-feed-digest/hybrid"
PACKAGES = HOME / sys.implementation.cache_tag
REVISION = "614241f622f53c4eeff9890bdc4f31cfecc418b3"
BASE = f"https://huggingface.co/intfloat/multilingual-e5-small/resolve/{REVISION}/onnx/"
MODEL = "model_qint8_avx512_vnni.onnx"
FILES = {
    MODEL: "dd476dd0c2514e9b9be83aeb3853fac0763e0bdf4a71645407587d77c48a2d88",
    "tokenizer.json": "0b44a9d7b51c3c62626640cda0e2c2f70fdacdc25bbbd68038369d14ebdf4c39",
}


def download(name, expected):
    path = HOME / name
    if path.exists() and hashlib.sha256(path.read_bytes()).hexdigest() == expected:
        return
    print(f"{name}を取得中…", flush=True)
    with urlopen(BASE + name, timeout=120) as response:
        data = response.read(128 * 1024 * 1024)
    if hashlib.sha256(data).hexdigest() != expected:
        raise ValueError(f"{name}のSHA-256が一致しません。")
    path.write_bytes(data)


if __name__ == "__main__":
    if (sys.implementation.name != "cpython" or not (3, 10) <= sys.version_info[:2] <= (3, 13)
            or sysconfig.get_config_var("Py_GIL_DISABLED")):
        sys.exit("ハイブリッド検索には通常版のCPython 3.10〜3.13を使ってください。")
    os.umask(0o077)
    HOME.mkdir(parents=True, exist_ok=True)
    if not shutil.which("uv"):
        sys.exit("uvをインストールしてから再実行してください。")
    for filename, checksum in FILES.items():
        download(filename, checksum)
    subprocess.run(["uv", "pip", "install", "--python", sys.executable,
                    "--target", str(PACKAGES), "--only-binary=:all:",
                    "numpy==2.2.6", "onnxruntime==1.23.2", "tokenizers==0.22.1"], check=True)
    print("ハイブリッド検索の準備ができました。アプリを再起動してください。")
