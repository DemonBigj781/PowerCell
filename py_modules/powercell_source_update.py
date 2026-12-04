"""Temporary source-only updater until PowerCell is in the Decky Plugin Store."""
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
import threading
from urllib.parse import quote

REPOSITORY = "DemonBigj781/PowerCell"
REPOSITORY_ID = 1483525287
API = "https://api.github.com/repos/" + REPOSITORY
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
    def get(self,suffix=""):
        # Use the host curl and trust store; do not inherit Decky's bundled
        # library search path or run a home-directory executable as root.
        with tempfile.TemporaryDirectory(prefix="powercell-github-") as temp:
            data=Path(temp)/"response.json"
            try:
                result=subprocess.run(
                    ["/usr/bin/curl","-q","--silent","--show-error","--proto","=https",
                     "--connect-timeout","6","--max-time","11","--max-filesize","2097152",
                     "--header","Accept: application/vnd.github+json",
                     "--header","X-GitHub-Api-Version: 2022-11-28",
                     "--user-agent","PowerCell-Decky","--output",str(data),
                     "--write-out","%{http_code}","--",API+suffix],
                    capture_output=True,timeout=13,text=True,
                    env={"PATH":"/usr/bin:/bin","LC_ALL":"C"})
            except (OSError,subprocess.SubprocessError) as e:
                raise UpdateError("Could not run the Deck's GitHub download client.") from e
            code=result.stdout.strip()
            if result.returncode in (51,60,77):
                raise UpdateError("The Deck could not validate GitHub's TLS certificate.")
            if result.returncode:
                raise UpdateError(f"GitHub connection failed (curl code {result.returncode}).")
            if code!="200":
                raise UpdateError(f"GitHub returned HTTP {code if code.isdigit() else 'unknown'}.")
            if not data.is_file() or not 0<data.stat().st_size<=2097152:
                raise UpdateError("GitHub response size is invalid.")
            return json.loads(data.read_bytes())

    def head(self):
        meta=self.get()
        if meta.get("id")!=REPOSITORY_ID or meta.get("full_name")!=REPOSITORY:
            raise UpdateError("The GitHub repository identity changed.")
        ref=self.get("/git/ref/heads/main")
        target=ref.get("object",{})
        commit=target.get("sha")
        if target.get("type")!="commit" or not valid_sha(commit):
            raise UpdateError("GitHub did not return a valid main-branch commit.")
        return commit

    def file(self,path,commit):
        if path not in FILES or not valid_sha(commit):
            raise UpdateError("Unexpected file or GitHub commit.")
        record=self.get("/contents/"+quote(path,safe="/")+"?ref="+commit)
        if record.get("type")!="file" or record.get("encoding")!="base64" or record.get("path")!=path:
            raise UpdateError("GitHub did not return the expected source file.")
        data=base64.b64decode("".join(record["content"].split()),validate=True)
        if not 0<len(data)<=1024*1024 or len(data)!=record.get("size"):
            raise UpdateError("Invalid source file size.")
        blob=hashlib.sha1(f"blob {len(data)}\0".encode()+data).hexdigest()
        if blob!=record.get("sha"):
            raise UpdateError("Source contents did not match GitHub's blob ID.")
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
        api=GitHub()
        phase = "finding the public GitHub commit"
        commit=api.head()
        marker=root/".powercell-source-revision"
        if os.path.lexists(marker) and protected(marker) and marker.read_text().strip()==commit:
            return {"status":"current","revision":commit[:8]}
        phase = "downloading and checking the source files"
        files={name:api.file(name,commit) for name in FILES}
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
