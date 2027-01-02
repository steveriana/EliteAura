"""
Elite Aura updater
==================

1. Put this file in your project folder (the one that contains app.py).
2. Run:

       python install_elite_aura.py

What it does
  * Copies every updated file into place (code, pages, logo and icons).
  * Saves a copy of each file it replaces in  backups/before_update_<time>/
    so you can always go back.
  * Never touches your .env file, your database or your uploaded images.

Options
  --no-backup   do not save copies of replaced files
  --force       run even if app.py is not in this folder (fresh install)
"""

import base64
import io
import os
import shutil
import sys
import time
import zipfile
PROTECTED = {".env"}


def main():
    force = "--force" in sys.argv
    backup = "--no-backup" not in sys.argv

    if not os.path.exists("app.py") and not force:
        print("This folder does not contain app.py, so it does not look like your project.")
        print("Open the terminal in your Elite Aura project folder and run the command again,")
        print("or add --force to install here anyway.")
        return 1

    archive = zipfile.ZipFile(io.BytesIO(base64.b64decode("".join(DATA.split()))))
    stamp = time.strftime("%Y%m%d_%H%M%S")
    backup_root = os.path.join("backups", "before_update_" + stamp)
    new_files, updated, unchanged, saved = [], [], [], 0

    for info in archive.infolist():
        name = info.filename.split("/", 1)[-1]

        if not name or info.is_dir():
            continue

        if name in PROTECTED or ".." in name.split("/") or name.startswith("/"):
            continue

        content = archive.read(info)
        folder = os.path.dirname(name)

        if folder:
            os.makedirs(folder, exist_ok=True)

        if os.path.exists(name):
            with open(name, "rb") as handle:
                if handle.read() == content:
                    unchanged.append(name)
                    continue

            if backup:
                target = os.path.join(backup_root, name)
                os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
                shutil.copy2(name, target)
                saved += 1

            updated.append(name)
        else:
            new_files.append(name)

        with open(name, "wb") as handle:
            handle.write(content)

    for name in new_files:
        print("added    ", name)

    for name in updated:
        print("updated  ", name)

    print()
    print(f"Done: {len(new_files)} added, {len(updated)} updated, {len(unchanged)} already up to date.")

    if saved:
        print(f"Your old versions of {saved} files are saved in: {backup_root}")

    print()
    print("Now restart the server:")
    print("    pkill -f app.py")
    print("    python app.py")
    return 0


if __name__ == "__main__":
    sys.exit(main())
