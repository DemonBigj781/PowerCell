"""Temporary source-only updater until PowerCell is in the Decky Plugin Store."""
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
import threading

REPOSITORY = "DemonBigj781/PowerCell"
SOURCE_URL = "https://github.com/" + REPOSITORY + ".git"
MAX_FILE_SIZE = 1024 * 1024
FILES = (
    "py_modules/hardware_locks.py", "py_modules/fan_calibration.py",
    "py_modules/telemetry.py", "py_modules/powercell_source_update.py",
    "dist/index.js", "main.py", "package.json"
)
LOCK = threading.Lock()
HEX_SHA = re.compile(r"^[0-9a-f]{40}$")

class UpdateError(Exception):
    pass

def valid_sha(value):
    return isinstance(value,str) and HEX_SHA.fullmatch(value) is not None

class GitHub:
    def __init__(self, root):
        self.root = Path(root)
        self.env = {
            "PATH": "/usr/bin:/bin", "LC_ALL": "C", "HOME": str(self.root),
            "XDG_CONFIG_HOME": str(self.root), "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_SYSTEM": "/dev/null", "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_TERMINAL_PROMPT": "0", "GIT_ALLOW_PROTOCOL": "https",
        }

    def _git(self, *args, timeout=8):
        # Use an isolated bare store; never check out or execute fetched code.
        # Bound pack writes as well as time, and disallow redirects and credentials.
        try:
            result = subprocess.run(
                ["/usr/bin/prlimit", "--fsize=16777216:16777216", "--",
                 "/usr/bin/git", "-C", str(self.root), "-c", "http.followRedirects=false",
                 "-c", "credential.helper=", "-c", "core.hooksPath=/dev/null",
                 "-c", "fetch.fsckObjects=true", *args],
                capture_output=True, timeout=timeout, env=self.env,
            )
        except (OSError, subprocess.SubprocessError) as e:
            raise UpdateError("The Deck's Git client could not finish the request.") from e
        if result.returncode:
            raise UpdateError("Could not read verified PowerCell source through Git.")
        return result.stdout

    def head(self):
        self._git("init", "--bare", "--template=", "--quiet")
        self._git(
            "fetch", "--quiet", "--depth=1", "--no-tags", "--no-recurse-submodules",
            "--no-auto-maintenance", SOURCE_URL, "refs/heads/main", timeout=20,
        )
        commit = self._git("rev-parse", "--verify", "FETCH_HEAD^{commit}").decode("ascii").strip()
        if not valid_sha(commit):
            raise UpdateError("GitHub did not return a valid main-branch commit.")
        return commit

    def file(self, path, commit):
        if path not in FILES or not valid_sha(commit):
            raise UpdateError("Unexpected file or GitHub commit.")
        entry = self._git("ls-tree", "-z", "-l", commit, "--", path)
        fields, sep, name = entry.removesuffix(b"\0").partition(b"\t")
        meta = fields.split()
        if not sep or name != path.encode() or len(meta) != 4 or meta[:2] not in (
            [b"100644", b"blob"], [b"100755", b"blob"],
        ):
            raise UpdateError("Git did not return the expected regular source file.")
        blob = meta[2].decode("ascii")
        size = int(meta[3])
        if not valid_sha(blob) or not 0 < size <= MAX_FILE_SIZE:
            raise UpdateError("Invalid source file size or object ID.")
        data = self._git("cat-file", "blob", blob)
        if len(data) != size:
            raise UpdateError("Invalid source file size.")
        return data


def validate(files):
    if set(files)!=set(FILES) or json.loads(files["package.json"]).get("name")!="powercell":
        raise UpdateError("Source files are not a PowerCell update.")
    for name,data in files.items():
        if name.endswith(".py"):compile(data,name,"exec")
    if b'"name":"PowerCell"' not in files["dist/index.js"]:
        raise UpdateError("The downloaded UI does not identify itself as PowerCell.")

def protected(path,directory=False):
    s=path.lstat()
    check=stat.S_ISDIR if directory else stat.S_ISREG
    return s.st_uid==0 and not (s.st_mode & 0o022) and check(s.st_mode)

def install(root,files,commit):
    if root.name!="PowerCell" or not all(protected(root/p,True) for p in ("","dist","py_modules")):
        raise UpdateError("Unexpected install directory ownership.")
    if not all(protected(root/n) for n in FILES):
        raise UpdateError("Unexpected installed file ownership. No files changed.")
    marker=root/".powercell-source-revision"
    if os.path.lexists(marker) and not protected(marker):
        raise UpdateError("The source revision marker is unsafe.")
    with tempfile.TemporaryDirectory(prefix=".powercell-stage-",dir=root) as tmp:
        stage=Path(tmp)
        backup=Path(tempfile.mkdtemp(prefix=".powercell-source-backup-",dir=root))
        for i,n in enumerate(FILES):
            previous=backup/n
            previous.parent.mkdir(parents=True,exist_ok=True)
            shutil.copy2(root/n,previous)
            new=stage/str(i)
            new.write_bytes(files[n])
            new.chmod(stat.S_IMODE((root/n).stat().st_mode))
        (stage/"revision").write_text(commit+"\n")
        changed=[]
        try:
            for i,n in enumerate(FILES):
                if (root/n).read_bytes()==files[n]:continue
                (stage/str(i)).replace(root/n)
                changed.append(n)
            (stage/"revision").replace(marker)
        except OSError as e:
            for n in reversed(changed):
                shutil.copy2(backup/n,root/n)
            raise UpdateError("Install failed; previous PowerCell files were restored.") from e

def update_now():
    if not LOCK.acquire(blocking=False):
        return {"status":"error","message":"A PowerCell update is already running."}
    phase = "checking whether calibration is active"
    try:
        from fan_calibration import active,UNIT
        if active(UNIT):raise UpdateError("Wait for fan calibration to finish.")
        root=Path(os.environ["DECKY_PLUGIN_DIR"])
        with tempfile.TemporaryDirectory(prefix="powercell-git-") as temp:
            api = GitHub(temp)
            phase = "finding the public GitHub commit"
            commit = api.head()
            marker = root / ".powercell-source-revision"
            if os.path.lexists(marker) and protected(marker) and marker.read_text().strip() == commit:
                return {"status": "current", "revision": commit[:8]}
            phase = "downloading and checking the source files"
            files = {name: api.file(name, commit) for name in FILES}
        validate(files)
        if active(UNIT):raise UpdateError("Wait for fan calibration to finish.")
        phase = "installing the verified files"
        install(root,files,commit)
        return {"status":"updated","revision":commit[:8]}
    except UpdateError as e:
        return {"status":"error","message":f"{e} ({phase}.)"}
    except (OSError,ValueError,TypeError,KeyError,SyntaxError,subprocess.SubprocessError):
        return {"status":"error","message":f"PowerCell failed while {phase}."}
    finally:
        LOCK.release()
