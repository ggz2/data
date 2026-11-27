import base64
import hashlib
import hmac
import json
import mimetypes
import os
import time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlsplit
from urllib.request import Request, urlopen


ROOT = Path(__file__).resolve().parent
LOGIN_FILE = ROOT / "login.json"
OWNER = "ggz2"
REPO = "data"
COOKIE_NAME = "gallery_session"
SESSION_TTL_SECONDS = 8 * 60 * 60
GITHUB_API = f"https://api.github.com/repos/{OWNER}/{REPO}"
MEDIA_EXTENSIONS = {
    "3g2", "3gp", "aac", "aif", "aiff", "amr", "apng", "avi", "avif",
    "bmp", "caf", "flac", "flv", "gif", "heic", "heif", "ico", "jfif",
    "jif", "jpe", "jpeg", "jpg", "jxl", "m2ts", "m2v", "m4a", "m4v",
    "mid", "midi", "mkv", "mov", "mp3", "mp4", "mpe", "mpeg", "mpga",
    "mpg", "mts", "oga", "ogg", "ogv", "opus", "png", "svg", "tif",
    "tiff", "ts", "wav", "webm", "webp", "wma", "wmv",
}
MEDIA_MIME_TYPES = {
    "3g2": "video/3gpp2",
    "3gp": "video/3gpp",
    "aif": "audio/aiff",
    "aiff": "audio/aiff",
    "amr": "audio/amr",
    "avi": "video/x-msvideo",
    "caf": "audio/x-caf",
    "flv": "video/x-flv",
    "heic": "image/heic",
    "heif": "image/heif",
    "jfif": "image/jpeg",
    "jif": "image/jpeg",
    "jpe": "image/jpeg",
    "jpeg": "image/jpeg",
    "jpg": "image/jpeg",
    "jxl": "image/jxl",
    "m2ts": "video/mp2t",
    "m2v": "video/mpeg",
    "mid": "audio/midi",
    "midi": "audio/midi",
    "mkv": "video/x-matroska",
    "mov": "video/quicktime",
    "mpe": "video/mpeg",
    "mpeg": "video/mpeg",
    "mpga": "audio/mpeg",
    "mpg": "video/mpeg",
    "mts": "video/mp2t",
    "ts": "video/mp2t",
    "wma": "audio/x-ms-wma",
    "wmv": "video/x-ms-wmv",
}
_repo_cache = {"expires": 0, "branch": None}
_tree_cache = {"expires": 0, "files": None, "directories": None}


class RequestError(Exception):
    def __init__(self, status, message):
        self.status = status
        self.message = message


def session_secret():
    secret = os.environ.get("SESSION_SECRET")
    if not secret:
        raise RuntimeError("SESSION_SECRET is required to start the gallery server.")
    return secret.encode("utf-8")


def validate_folders(folders):
    if not isinstance(folders, list):
        raise ValueError("The account has no valid folder list.")

    normalized = []
    for folder in folders:
        if not isinstance(folder, str):
            raise ValueError("Folder entries must be project-relative paths.")
        folder = folder.strip()
        if folder == ".":
            normalized.append(folder)
            continue
        parts = folder.split("/")
        if (
            not folder
            or folder.startswith("/")
            or "\\" in folder
            or any(part in ("", ".", "..") for part in parts)
        ):
            raise ValueError("Folder entries must be valid project-relative paths.")
        normalized.append(folder)
    return list(dict.fromkeys(normalized))


def load_users():
    try:
        with LOGIN_FILE.open(encoding="utf-8") as login_file:
            data = json.load(login_file)
    except (OSError, json.JSONDecodeError) as error:
        raise RequestError(503, "Demo login is not configured.") from error

    users = data.get("users") if isinstance(data, dict) else None
    if not isinstance(users, list):
        raise RequestError(503, "Demo login is not configured.")
    return users


def find_user(username):
    for user in load_users():
        if isinstance(user, dict) and user.get("username") == username:
            try:
                folders = validate_folders(user.get("folders"))
            except ValueError as error:
                raise RequestError(503, "This account has invalid folder rules.") from error
            return {"username": username, "folders": folders}
    return None


def path_is_allowed(path, folders):
    return any(
        (folder == "." and "/" not in path)
        or (folder != "." and path.startswith(f"{folder}/"))
        for folder in folders
    )


def missing_assigned_folders(folders, directories):
    known_directories = set(directories)
    return [
        folder for folder in folders
        if folder != "." and folder not in known_directories
    ]


def github_json(url):
    request = Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "Project-Gallery-Demo",
        },
    )
    try:
        with urlopen(request, timeout=20) as response:
            return json.loads(response.read().decode("utf-8"))
    except (HTTPError, URLError, TimeoutError, json.JSONDecodeError) as error:
        raise RequestError(502, "The media repository is temporarily unavailable.") from error


def get_default_branch():
    now = time.monotonic()
    if _repo_cache["branch"] and _repo_cache["expires"] > now:
        return _repo_cache["branch"]
    repo_data = github_json(GITHUB_API)
    branch = repo_data.get("default_branch") if isinstance(repo_data, dict) else None
    if not isinstance(branch, str) or not branch:
        raise RequestError(502, "The media repository did not return a default branch.")
    _repo_cache.update(branch=branch, expires=now + 300)
    return branch


def tree_url(tree_sha, recursive):
    url = f"{GITHUB_API}/git/trees/{quote(tree_sha, safe='')}"
    return f"{url}?recursive=1" if recursive else url


def collect_tree_paths(tree_sha=None, initial_data=None):
    files = set()
    directories = set()
    pending = [(tree_sha, "", initial_data)]

    while pending:
        current_sha, prefix, tree_data = pending.pop()
        if tree_data is None:
            tree_data = github_json(tree_url(current_sha, recursive=True))

        if not isinstance(tree_data, dict) or not isinstance(tree_data.get("tree"), list):
            raise RequestError(502, "The repository tree response was invalid.")

        if tree_data.get("truncated"):
            tree_data = github_json(tree_url(current_sha, recursive=False))
            if (
                not isinstance(tree_data, dict)
                or not isinstance(tree_data.get("tree"), list)
            ):
                raise RequestError(502, "The repository tree response was invalid.")
            if tree_data.get("truncated"):
                raise RequestError(
                    502,
                    "A repository folder could not be read completely.",
                )

            for entry in tree_data["tree"]:
                if not isinstance(entry, dict):
                    continue
                path = entry.get("path")
                entry_type = entry.get("type")
                if entry_type not in ("blob", "tree"):
                    continue
                if not isinstance(path, str) or not path:
                    raise RequestError(502, "The repository tree response was invalid.")

                full_path = f"{prefix}/{path}" if prefix else path
                if entry_type == "tree":
                    directories.add(full_path)
                else:
                    if path.rsplit(".", 1)[-1].lower() in MEDIA_EXTENSIONS:
                        files.add(full_path)
                    continue

                child_sha = entry.get("sha")
                if not isinstance(child_sha, str) or not child_sha:
                    raise RequestError(502, "The repository tree response was invalid.")
                pending.append((child_sha, full_path, None))
            continue

        for entry in tree_data["tree"]:
            if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
                continue

            path = entry["path"]
            full_path = f"{prefix}/{path}" if prefix else path
            if entry.get("type") == "tree":
                directories.add(full_path)
            elif (
                entry.get("type") == "blob"
                and path.rsplit(".", 1)[-1].lower() in MEDIA_EXTENSIONS
            ):
                files.add(full_path)

    return files, directories


def get_project_tree():
    now = time.monotonic()
    if (
        _tree_cache["files"] is not None
        and _tree_cache["directories"] is not None
        and _tree_cache["expires"] > now
    ):
        return {
            "files": _tree_cache["files"],
            "directories": _tree_cache["directories"],
        }

    branch = get_default_branch()
    tree_data = github_json(tree_url(branch, recursive=True))
    if not isinstance(tree_data, dict) or not isinstance(tree_data.get("tree"), list):
        raise RequestError(502, "The repository tree response was invalid.")

    if tree_data.get("truncated"):
        root_sha = tree_data.get("sha")
        if not isinstance(root_sha, str) or not root_sha:
            raise RequestError(502, "The repository tree response was invalid.")
        files, directories = collect_tree_paths(root_sha, initial_data=tree_data)
    else:
        files, directories = collect_tree_paths(initial_data=tree_data)

    project_tree = {
        "files": sorted(files),
        "directories": sorted(directories),
    }
    _tree_cache.update(
        files=project_tree["files"],
        directories=project_tree["directories"],
        expires=now + 30,
    )
    return project_tree


def get_media_files():
    return get_project_tree()["files"]


def media_content_type(path, upstream_type=""):
    extension = path.rsplit(".", 1)[-1].lower()
    guessed_type = MEDIA_MIME_TYPES.get(extension) or mimetypes.guess_type(path)[0]
    if guessed_type:
        return guessed_type

    upstream_type = upstream_type.split(";", 1)[0].strip()
    if upstream_type and upstream_type.lower() not in {
        "application/octet-stream",
        "binary/octet-stream",
    }:
        return upstream_type
    return "application/octet-stream"


def session_token(username, expires):
    payload = json.dumps(
        {"username": username, "expires": expires},
        separators=(",", ":"),
    ).encode("utf-8")
    encoded = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
    signature = hmac.new(session_secret(), encoded.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{encoded}.{signature}"


def decode_session(token):
    if not token or len(token) > 2048 or "." not in token:
        return None
    encoded, supplied_signature = token.rsplit(".", 1)
    if not encoded or any(
        character not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-"
        for character in encoded
    ):
        return None
    if len(supplied_signature) != 64 or any(
        character not in "0123456789abcdef" for character in supplied_signature
    ):
        return None
    expected_signature = hmac.new(
        session_secret(), encoded.encode("ascii"), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(supplied_signature, expected_signature):
        return None
    try:
        payload = json.loads(
            base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
        )
        username = payload.get("username")
        expires = payload.get("expires")
        if not isinstance(username, str) or not isinstance(expires, int):
            return None
        if expires <= int(time.time()):
            return None
    except (ValueError, TypeError, json.JSONDecodeError):
        return None
    return find_user(username)


class GalleryHandler(BaseHTTPRequestHandler):
    server_version = "ProjectGallery/1.0"

    def end_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "same-origin")
        super().end_headers()

    def send_json(self, status, data, extra_headers=None):
        payload = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(payload)))
        if extra_headers:
            for name, value in extra_headers:
                self.send_header(name, value)
        self.end_headers()
        self.wfile.write(payload)

    def send_message(self, status, message):
        self.send_json(status, {"error": message})

    def current_user(self):
        cookies = SimpleCookie()
        try:
            cookies.load(self.headers.get("Cookie", ""))
        except Exception:
            return None
        morsel = cookies.get(COOKIE_NAME)
        return decode_session(morsel.value if morsel else None)

    def set_session_cookie(self, token, max_age):
        secure = "https" in self.headers.get("X-Forwarded-Proto", "").lower()
        cookie = (
            f"{COOKIE_NAME}={token}; Path=/; HttpOnly; SameSite=Lax; "
            f"Max-Age={max_age}"
        )
        if secure:
            cookie += "; Secure"
        self.send_header("Set-Cookie", cookie)

    def do_GET(self):
        route = urlsplit(self.path).path
        if route in ("/", "/index.html"):
            try:
                page = (ROOT / "index.html").read_bytes()
            except OSError:
                self.send_message(500, "The gallery page is unavailable.")
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(page)))
            self.end_headers()
            self.wfile.write(page)
            return

        if route == "/api/session":
            try:
                user = self.current_user()
            except RequestError as error:
                self.send_message(error.status, error.message)
                return
            if not user:
                self.send_json(200, {"authenticated": False})
                return
            self.send_json(200, {"authenticated": True})
            return

        if route == "/api/files":
            try:
                user = self.current_user()
            except RequestError as error:
                self.send_message(error.status, error.message)
                return
            if not user:
                self.send_message(401, "Please log in to view media.")
                return
            try:
                project_tree = get_project_tree()
                files = [
                    path for path in project_tree["files"]
                    if path_is_allowed(path, user["folders"])
                ]
            except RequestError as error:
                self.send_message(error.status, error.message)
                return
            missing_folders = missing_assigned_folders(
                user["folders"], project_tree["directories"]
            )
            self.send_json(
                200,
                {"files": files, "missingFolders": missing_folders},
            )
            return

        if route.startswith("/media/"):
            self.serve_media(route[len("/media/"):])
            return

        self.send_message(404, "Not found.")

    def do_HEAD(self):
        route = urlsplit(self.path).path
        if route.startswith("/media/"):
            self.serve_media(route[len("/media/"):], head_only=True)
        else:
            self.send_message(404, "Not found.")

    def serve_media(self, encoded_path, head_only=False):
        try:
            user = self.current_user()
        except RequestError as error:
            self.send_message(error.status, error.message)
            return
        if not user:
            self.send_message(404, "Not found.")
            return

        try:
            path = unquote(encoded_path, errors="strict")
        except (UnicodeDecodeError, ValueError):
            self.send_message(404, "Not found.")
            return

        parts = path.split("/")
        extension = path.rsplit(".", 1)[-1].lower()
        if (
            not path
            or path.startswith("/")
            or "\\" in path
            or "\x00" in path
            or any(part in ("", ".", "..") for part in parts)
            or extension not in MEDIA_EXTENSIONS
            or not path_is_allowed(path, user["folders"])
        ):
            self.send_message(404, "Not found.")
            return

        try:
            branch = get_default_branch()
        except RequestError as error:
            self.send_message(error.status, error.message)
            return

        upstream_url = (
            f"https://raw.githubusercontent.com/{OWNER}/{REPO}/"
            f"{quote(branch, safe='')}/{quote(path, safe='/')}"
        )
        headers = {"User-Agent": "Project-Gallery-Demo"}
        range_header = self.headers.get("Range")
        if range_header and range_header.startswith("bytes="):
            headers["Range"] = range_header
        request = Request(upstream_url, headers=headers)

        try:
            with urlopen(request, timeout=30) as response:
                self.send_response(response.status)
                content_type = media_content_type(
                    path,
                    response.headers.get("Content-Type", ""),
                )
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Disposition", "inline")
                self.send_header("Cache-Control", "private, no-store")
                self.send_header("Accept-Ranges", response.headers.get("Accept-Ranges", "bytes"))
                for header in ("Content-Length", "Content-Range"):
                    value = response.headers.get(header)
                    if value:
                        self.send_header(header, value)
                self.end_headers()
                if not head_only:
                    while chunk := response.read(64 * 1024):
                        self.wfile.write(chunk)
        except HTTPError as error:
            status = 404 if error.code == 404 else 502
            self.send_message(status, "Media could not be retrieved.")
        except (URLError, TimeoutError, OSError):
            self.send_message(502, "Media could not be retrieved.")

    def do_POST(self):
        route = urlsplit(self.path).path
        if route == "/api/logout":
            self.send_json(
                200,
                {"authenticated": False},
                extra_headers=[("Set-Cookie", f"{COOKIE_NAME}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0")],
            )
            return
        if route != "/api/login":
            self.send_message(404, "Not found.")
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > 8192:
                raise ValueError
            credentials = json.loads(self.rfile.read(length))
        except (ValueError, json.JSONDecodeError):
            self.send_message(400, "Enter a username and password.")
            return

        username = credentials.get("username") if isinstance(credentials, dict) else None
        password = credentials.get("password") if isinstance(credentials, dict) else None
        if not isinstance(username, str) or not isinstance(password, str):
            self.send_message(400, "Enter a username and password.")
            return

        matched_user = None
        try:
            accounts = load_users()
        except RequestError as error:
            self.send_message(error.status, error.message)
            return

        for account in accounts:
            if not isinstance(account, dict):
                continue
            account_username = account.get("username")
            account_password = account.get("password")
            if (
                isinstance(account_username, str)
                and isinstance(account_password, str)
                and hmac.compare_digest(account_username.encode("utf-8"), username.encode("utf-8"))
                and hmac.compare_digest(account_password.encode("utf-8"), password.encode("utf-8"))
            ):
                try:
                    folders = validate_folders(account.get("folders"))
                except ValueError:
                    self.send_message(503, "This account has invalid folder rules.")
                    return
                matched_user = {"username": account_username, "folders": folders}
                break

        if not matched_user:
            self.send_message(401, "That username or password is incorrect.")
            return

        expires = int(time.time()) + SESSION_TTL_SECONDS
        token = session_token(matched_user["username"], expires)
        secure = "https" in self.headers.get("X-Forwarded-Proto", "").lower()
        cookie = (
            f"{COOKIE_NAME}={token}; Path=/; HttpOnly; SameSite=Lax; "
            f"Max-Age={SESSION_TTL_SECONDS}"
        )
        if secure:
            cookie += "; Secure"
        self.send_json(
            200,
            {"authenticated": True},
            extra_headers=[("Set-Cookie", cookie)],
        )


def main():
    session_secret()
    server = ThreadingHTTPServer(("0.0.0.0", 5000), GalleryHandler)
    print("Project Gallery server listening on port 5000.")
    server.serve_forever()


if __name__ == "__main__":
    main()
