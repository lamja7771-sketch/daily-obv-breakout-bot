from pathlib import Path
import shutil

source = Path("/mnt/data/main.py")
target = Path("/mnt/data/main_fixed.py")

# The source is the clean bot script; copy it to a clearly named replacement.
compile(source.read_text(encoding="utf-8"), str(source), "exec")
shutil.copyfile(source, target)

print(f"Created clean replacement: {target}")
print(f"Lines: {len(target.read_text(encoding='utf-8').splitlines())}")
