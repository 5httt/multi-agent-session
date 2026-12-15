"""Run the native folder dialog on its own GUI main thread."""

import json
import os
import subprocess
import sys
from pathlib import Path


def choose_directory(title, initial):
    from backend.agents.drivers import _process_tree

    with subprocess.Popen(
        [sys.executable, "-I", "-B", str(Path(__file__).resolve()), title, str(initial)],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        start_new_session=os.name != "nt",
    ) as proc, _process_tree(proc):
        output, _ = proc.communicate()
        if proc.returncode:
            raise OSError("Folder dialog failed")
        return json.loads(output)


if __name__ == "__main__":
    from tkinter import Tk, filedialog

    root = Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    try:
        folder = filedialog.askdirectory(
            parent=root, title=sys.argv[1], initialdir=sys.argv[2], mustexist=True,
        )
        print(json.dumps(folder or None))
    finally:
        root.destroy()
