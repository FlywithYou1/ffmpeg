#!/usr/bin/env python3
"""Collect the exact upstream source of every dependency linked into FFmpeg.

Usage: collect-dependency-sources.py --platform linux|macos|windows
    --output DIRECTORY --source-dir FFMPEG_SOURCE --install-root PREFIX
    [--vcpkg-root DIR] [--vcpkg-installed DIR] [--manifest-root DIR]

The output directory receives the collected sources plus ``source-inventory.json``:
a manifest of every package, the pkg-config modules it satisfies and the
SHA-256 of every stored file. ``package-runtime.py`` refuses to publish a
package whose inventory is incomplete, and ``verify-runtime.py`` re-checks the
inventory after the package was moved.

Only real, verified sources are recorded. A dependency that cannot be located
is an omission, and an omission makes the whole inventory incomplete.
"""
import argparse
import hashlib
import html
import json
import os
import platform
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import urllib.parse
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parent))
from dependency_modules import features_from_buildconf, is_macos_sdk_shim, required_modules, transitive_modules  # noqa: E402

INVENTORY = "source-inventory.json"
SCHEMA = 1
USER_AGENT = "ffmpeg-multi-vendor-build/1.0"


class CollectError(RuntimeError):
    pass


def run(args, *, env=None, cwd=None, check=True, timeout=1800):
    try:
        result = subprocess.run([str(a) for a in args], stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True,
                                encoding="utf-8", errors="replace", env=env,
                                cwd=cwd, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CollectError(f"Cannot run {args[0]}: {exc}") from exc
    if check and result.returncode:
        raise CollectError(f"Command failed ({result.returncode}): {' '.join(map(str, args))}\n{result.stdout}")
    return result


def digest(path, algorithm="sha256"):
    hasher = hashlib.new(algorithm)
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            hasher.update(block)
    return hasher.hexdigest()


def download(url, target, algorithm, expected):
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=600) as response, Path(target).open("wb") as stream:
        shutil.copyfileobj(response, stream)
    actual = digest(target, algorithm)
    if expected and actual.lower() != expected.lower():
        Path(target).unlink()
        raise CollectError(f"Checksum mismatch for {url}: expected {expected}, got {actual}")
    return actual


def build_configuration(ffmpeg_binary, source_dir):
    """Return the configure command line recorded in the build."""
    binary = Path(ffmpeg_binary)
    if binary.is_file():
        result = run([binary, "-buildconf"], check=False, timeout=120)
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout
    config = Path(source_dir) / "ffbuild" / "config.mak"
    if config.is_file():
        text = config.read_text(encoding="utf-8", errors="replace")
        if "--enable-" in text:
            return text
    raise CollectError("Cannot determine the FFmpeg build configuration")


def collect_required(pkg_config, modules):
    """Expand the module list with the transitive pkg-config requirements."""
    def query(option, module):
        return run([pkg_config, option, module], check=False, timeout=60).stdout.splitlines()
    return transitive_modules(modules, query)


def resolve_modules(pkg_config, modules, install_root):
    """Resolve modules to their .pc location, skipping locally built ones.

    A module without a .pc file (snappy never ships one) is returned with
    ``pcfile=None`` so the platform collector can attribute it by library file
    instead of silently dropping it from coverage.
    """
    resolved = []
    root = Path(install_root).resolve()
    for module in modules:
        query = run([pkg_config, "--variable=pcfiledir", module], check=False, timeout=60)
        directory = query.stdout.strip()
        version = run([pkg_config, "--modversion", module], check=False, timeout=60).stdout.strip()
        if query.returncode or not directory:
            resolved.append({"module": module, "pcfile": None, "version": version or "unknown"})
            continue
        path = Path(directory) / (module + ".pc")
        if not path.is_file():
            resolved.append({"module": module, "pcfile": None, "version": version or "unknown"})
            continue
        # pcfiledir only tells us where the .pc was found. On macOS the build
        # copies Homebrew .pc files into the install prefix, so use the .pc's
        # declared prefix to distinguish local builds from third-party shims.
        prefix_query = run([pkg_config, "--variable=prefix", module], check=False, timeout=60)
        prefix = prefix_query.stdout.strip() if prefix_query.returncode == 0 else ""
        origin = Path(prefix) if prefix else Path(directory)
        try:
            inside = origin.resolve().is_relative_to(root)
        except (OSError, ValueError):
            inside = False
        if inside:
            # Built by this project (VMAF, zimg); its source is archived already.
            continue
        try:
            copied_shim = path.resolve().is_relative_to(root)
        except (OSError, ValueError):
            copied_shim = False
        if copied_shim and prefix:
            real_prefix = Path(prefix).resolve()
            candidates = []
            libdir_query = run([pkg_config, "--variable=libdir", module], check=False, timeout=60)
            libdir = libdir_query.stdout.strip() if libdir_query.returncode == 0 else ""
            if libdir:
                candidates.append(Path(libdir) / "pkgconfig" / (module + ".pc"))
            for subdir in ("lib", "lib64", "share"):
                candidates.append(real_prefix / subdir / "pkgconfig" / (module + ".pc"))
            candidates.extend(sorted(real_prefix.glob(f"lib/*/pkgconfig/{module}.pc")))
            candidates.extend(sorted(real_prefix.glob(f"lib64/*/pkgconfig/{module}.pc")))
            original = next((candidate for candidate in candidates if candidate.is_file()), None)
            if original is not None:
                path = original
        resolved.append({"module": module, "pcfile": str(path), "version": version or "unknown"})
    return resolved


def store_tree(root, source, destination):
    """Copy a directory tree, keeping only regular files."""
    source = Path(source)
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    stored = []
    for path in sorted(source.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        relative = path.relative_to(source)
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
        stored.append(target)
    return stored


def record_files(record, root, files):
    for path in files:
        relative = Path(path).relative_to(root).as_posix()
        record["files"][relative] = digest(path)


# ---------------------------------------------------------------- Linux (apt)

def write_privileged(path, text):
    """Write a file that may live under a root-owned directory (for example /etc/apt)."""
    try:
        path.write_text(text, encoding="utf-8")
        return
    except PermissionError:
        pass
    process = subprocess.run(["sudo", "tee", str(path)], input=text, text=True,
                             encoding="utf-8", stdout=subprocess.DEVNULL,
                             stderr=subprocess.PIPE, check=False)
    if process.returncode:
        raise CollectError(f"Cannot write {path}: {process.stderr.strip()}")


UBUNTU_AZURE_MIRROR = "http://azure.archive.ubuntu.com/ubuntu/"
UBUNTU_MIRROR_URI = re.compile(
    r"(?:https?://(?:(?:azure\.archive|us-east-2\.ec2\.archive|archive|security|ports)\.ubuntu\.com/ubuntu(?:-ports)?/?)|mirror\+file:/etc/apt/apt-mirrors\.txt)"
)


def azure_ubuntu_mirror(value):
    """Force Ubuntu archive/mirrorlist URIs to the Azure Ubuntu mirror."""
    return UBUNTU_MIRROR_URI.sub(UBUNTU_AZURE_MIRROR, value)


def enable_deb_src(apt_root=Path("/etc/apt")):
    """Add matching deb-src entries so that apt-get source can run."""
    legacy = []
    deb822 = []
    sources_list = apt_root / "sources.list"
    if sources_list.is_file():
        for line in sources_list.read_text(encoding="utf-8", errors="replace").splitlines():
            stripped = line.strip()
            if stripped.startswith("deb ") and ("://" in stripped or "mirror+file:" in stripped):
                legacy.append(azure_ubuntu_mirror(stripped.replace("deb ", "deb-src ", 1)))
    directory = apt_root / "sources.list.d"
    if directory.is_dir():
        for path in sorted(directory.glob("*.sources")):
            text = path.read_text(encoding="utf-8", errors="replace")
            for stanza in text.split("\n\n"):
                if "Types: deb" not in stanza:
                    continue
                fields = {}
                for line in stanza.splitlines():
                    if ":" in line and not line.startswith((" ", "\t")):
                        key, _, value = line.partition(":")
                        fields[key.strip()] = value.strip()
                if not fields.get("URIs") or not fields.get("Suites"):
                    continue
                uris = " ".join(azure_ubuntu_mirror(token) for token in fields["URIs"].split())
                deb822.append("Types: deb-src\nURIs: {0}\nSuites: {1}\nComponents: {2}\n".format(
                    uris, fields.get("Suites"), fields.get("Components", "main")))
    if legacy:
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except PermissionError:
            pass
        write_privileged(directory / "ffmpeg-deb-src.list", "\n".join(legacy) + "\n")
    if deb822:
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except PermissionError:
            pass
        write_privileged(directory / "ffmpeg-deb-src.sources", "\n".join(deb822))
    if not legacy and not deb822:
        raise CollectError("No deb-src entries could be derived from the apt configuration")
    run(["sudo", "apt-get", "update", "-qq"], timeout=1800)


def dpkg_owner(path):
    """Return the dpkg package owning a file, or None."""
    result = run(["dpkg-query", "-S", str(path)], check=False, timeout=120)
    if result.returncode:
        return None
    match = re.search(r"^(.+?):\s+/", result.stdout, re.M)
    return match[1].split(", ")[0] if match else None


def dpkg_source_package(binary_package):
    fields = "${binary:Package}\t${source:Package}\t${source:Version}\n"
    result = run(["dpkg-query", "-W", "-f=" + fields, binary_package], check=False, timeout=120)
    if result.returncode:
        return None
    parts = result.stdout.strip().split("\t")
    if len(parts) < 3 or not parts[1]:
        return None
    return {"source_package": parts[1], "source_version": parts[2]}


LAUNCHPAD_SOURCE_URL = "https://launchpad.net/ubuntu/+source/{name}/{version}"


def launchpad_source_urls(name, version):
    """Return the direct source-file URLs Launchpad lists for an exact version.

    Ubuntu drops superseded source versions from the apt Sources index while
    the runner image can still carry the matching binary package. Launchpad
    keeps the version's page (and files) available, so the collector can still
    obtain the corresponding source instead of recording a false omission.
    """
    source_version = str(version).split(":", 1)[-1]
    page = LAUNCHPAD_SOURCE_URL.format(
        name=urllib.parse.quote(name), version=urllib.parse.quote(source_version))
    request = urllib.request.Request(page, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            document = response.read().decode("utf-8", errors="replace")
    except OSError as exc:
        raise CollectError(f"Launchpad source page unavailable for {name}={version}: {exc}") from exc
    urls = []
    for href in re.findall(r'<a[^>]+href="([^"]+)"', document):
        href = html.unescape(href)
        if "+sourcefiles/" not in href:
            continue
        url = urllib.parse.urljoin(page, href)
        if url not in urls:
            urls.append(url)
    if not any(url.lower().endswith(".dsc") for url in urls):
        raise CollectError(f"Launchpad has no source files for {name}={version}")
    return urls


def fetch_launchpad_source(work, name, version):
    urls = launchpad_source_urls(name, version)
    downloaded = []
    for url in urls:
        filename = urllib.parse.unquote(Path(urllib.parse.urlparse(url).path).name)
        if not filename:
            continue
        target = work / filename
        download(url, target, "sha256", None)
        downloaded.append(target)
    dsc = next((path for path in downloaded if path.suffix == ".dsc"), None)
    if dsc is None:
        raise CollectError(f"Launchpad source for {name}={version} has no .dsc file")
    result = run(["dpkg-source", "-x", str(dsc)], cwd=work, check=False, timeout=3600)
    if result.returncode:
        raise CollectError(f"dpkg-source -x {dsc.name} failed: {result.stdout.strip()[:400]}")


def collect_linux(output, modules):
    records = []
    omissions = []
    work = output / "work"
    work.mkdir(parents=True, exist_ok=True)
    enable_deb_src()
    packages = {}
    for entry in modules:
        if not entry["pcfile"]:
            omissions.append(f"{entry['module']}: no pkg-config metadata to attribute")
            continue
        owner = dpkg_owner(entry["pcfile"])
        if not owner:
            omissions.append(f"{entry['module']}: no dpkg owner for {entry['pcfile']}")
            continue
        packages.setdefault(owner, []).append(entry["module"])
    for binary, owned in sorted(packages.items()):
        source = dpkg_source_package(binary)
        if not source:
            omissions.append(f"{binary}: no source package")
            continue
        name, version = source["source_package"], source["source_version"]
        result = run(["apt-get", "source", f"{name}={version}"], cwd=work, check=False, timeout=3600)
        if result.returncode:
            try:
                fetch_launchpad_source(work, name, version)
            except (CollectError, OSError) as exc:
                detail = result.stdout.strip()[:400]
                omissions.append(f"apt-get source {name}={version} failed: {detail}; "
                                 f"Launchpad fallback failed: {exc}")
                continue
        extracted = work / f"{name}-{version}"
        if not extracted.is_dir():
            candidates = sorted(p for p in work.iterdir() if p.is_dir() and p.name.startswith(name))
            if not candidates:
                omissions.append(f"{name}={version}: source extraction produced no directory")
                continue
            extracted = candidates[0]
        # Debian versions may carry an epoch ("1:0.17.4-2"); ":" is not portable
        # in archive member paths and is rejected by the manifest validator.
        safe_version = str(version).replace(":", "_")
        destination = output / "sources" / "dpkg" / f"{name}-{safe_version}"
        files = store_tree(output / "sources" / "dpkg", extracted, destination)
        for extra in sorted(work.glob(f"{name}-{version}*.tar.*")) + sorted(work.glob(f"{name}*.diff.gz")):
            files.append(shutil.copy2(extra, output / "sources" / "dpkg" / extra.name))
        record = {"id": f"dpkg:{name}@{version}", "manager": "dpkg", "package": name,
                  "version": version, "binary_package": binary, "modules": sorted(owned), "files": {}}
        record_files(record, output, files)
        records.append(record)
        shutil.rmtree(extracted, ignore_errors=True)
    return records, omissions


# ---------------------------------------------------------------- macOS (brew)

def brew_formula_source(formula, env=None):
    """Return stable source metadata from Homebrew's JSON API.

    Homebrew installs formulae through the JSON API and no longer keeps
    Formula/*.rb files on disk, so `brew cat` fails for most installations.
    `brew info --json=v2 --formula` works in API mode and includes the stable
    archive checksum or, for VCS formulae, the exact revision/tag.
    """
    result = run(["brew", "info", "--json=v2", "--formula", formula],
                 check=False, timeout=300, env=env)
    if result.returncode != 0:
        return None
    text = result.stdout
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    json_text = text[start:end + 1]
    try:
        payload = json.loads(json_text)
    except json.JSONDecodeError:
        return None
    formulae = payload.get("formulae") if isinstance(payload, dict) else None
    if not isinstance(formulae, list) or not formulae:
        return None
    stable = (formulae[0].get("urls") or {}).get("stable") or {}
    url = stable.get("url")
    if not url:
        return None
    return {"url": url, "checksum": stable.get("checksum") or None,
            "revision": stable.get("revision") or None,
            "tag": stable.get("tag") or None, "info": json_text}


def archive_git_source(url, archive, work, *, revision=None, tag=None, prefix):
    """Create a source tarball for a git-based Homebrew formula at its pinned ref."""
    if not revision and not tag:
        raise CollectError(f"Homebrew formula source has no checksum or git revision: {url}")
    repo = work / (archive.name + ".git")
    shutil.rmtree(repo, ignore_errors=True)
    repo.mkdir(parents=True, exist_ok=True)
    try:
        if tag:
            run(["git", "clone", "--depth", "1", "--branch", tag, url, str(repo)],
                timeout=3600)
            target = "HEAD"
        else:
            run(["git", "init", "-q", str(repo)], timeout=120)
            run(["git", "-C", str(repo), "remote", "add", "origin", url], timeout=120)
            fetched = run(["git", "-C", str(repo), "fetch", "--depth", "1",
                           "origin", revision], check=False, timeout=3600)
            if fetched.returncode:
                # Some hosts do not allow fetching an unadvertised commit SHA.
                fetched = run(["git", "-C", str(repo), "fetch", "--depth", "1",
                               "origin"], check=False, timeout=3600)
            if fetched.returncode:
                run(["git", "-C", str(repo), "fetch", "origin"], timeout=3600)
            target = revision or "FETCH_HEAD"
        if revision and run(["git", "-C", str(repo), "cat-file", "-e",
                             f"{revision}^{{commit}}"], check=False,
                            timeout=60).returncode:
            run(["git", "-C", str(repo), "fetch", "origin"], timeout=3600)
            target = revision
        actual = run(["git", "-C", str(repo), "rev-parse", "--verify",
                      f"{target}^{{commit}}"], timeout=60).stdout.strip()
        if revision and actual != revision:
            # A moved/mispointed tag must not silently archive another commit.
            fetched = run(["git", "-C", str(repo), "fetch", "--depth", "1",
                           "origin", revision], check=False, timeout=3600)
            if fetched.returncode:
                run(["git", "-C", str(repo), "fetch", "origin"], timeout=3600)
            actual = run(["git", "-C", str(repo), "rev-parse", "--verify",
                          f"{revision}^{{commit}}"], timeout=60).stdout.strip()
        if revision and actual != revision:
            raise CollectError(f"git revision mismatch for {url}: "
                               f"expected {revision}, got {actual}")
        run(["git", "-C", str(repo), "archive", "--format=tar.gz",
             f"--prefix={prefix}/", "-o", str(archive), actual], timeout=600)
    finally:
        shutil.rmtree(repo, ignore_errors=True)


def brew_library(module, env):
    """Locate the Homebrew keg library for a module that ships no .pc file.

    ``brew --prefix`` is the documented way, but it can fail in CI (auto-update,
    tap state). Fall back to the Cellar layout Homebrew always uses.
    """
    prefix = run(["brew", "--prefix", module], check=False, timeout=300, env=env)
    candidate = prefix.stdout.strip() if prefix.returncode == 0 else ""
    roots = []
    if candidate:
        roots.append(Path(candidate))
    for base in ("/opt/homebrew/Cellar", "/usr/local/Cellar"):
        directory = Path(base) / module
        if directory.is_dir():
            roots.extend(sorted((p for p in directory.iterdir() if p.is_dir()), reverse=True))
    for root in roots:
        libdir = root / "lib"
        if not libdir.is_dir():
            continue
        for pattern in ("lib*.dylib", "lib*.a"):
            for library in sorted(libdir.glob(pattern)):
                return str(library)
    return None


def collect_macos(output, modules):
    records = []
    omissions = []
    system_modules = []
    cache = output / "work" / "brew-cache"
    cache.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env["HOMEBREW_CACHE"] = str(cache)
    env["HOMEBREW_NO_AUTO_UPDATE"] = "1"
    env["HOMEBREW_NO_ENV_HINTS"] = "1"
    git_work = output / "work" / "homebrew-git"
    git_work.mkdir(parents=True, exist_ok=True)
    formulas = {}
    for entry in modules:
        if not entry["pcfile"]:
            # snappy ships no .pc; Homebrew still installs the library, so look
            # for it by name and attribute the owning keg.
            located = brew_library(entry["module"], env)
            if not located:
                omissions.append(f"{entry['module']}: no .pc and no Homebrew library found")
                continue
            entry = {**entry, "pcfile": located}
        # /opt/homebrew/opt/<formula> is a symlink into Cellar; resolve it
        # before looking for the keg path.
        pcfile = Path(entry["pcfile"]).resolve()
        parts = pcfile.parent.parts
        if "Cellar" not in parts:
            # Apple ships zlib, bzip2 and iconv in the SDK; Homebrew only adds a
            # .pc shim under Library/Homebrew/os/mac/pkgconfig, never a keg.
            if is_macos_sdk_shim(str(pcfile)):
                system_modules.append(entry["module"])
                continue
            omissions.append(f"{entry['module']}: {entry['pcfile']} is not a Homebrew keg")
            continue
        index = parts.index("Cellar")
        if len(parts) < index + 3:
            omissions.append(f"{entry['module']}: malformed Homebrew path {entry['pcfile']}")
            continue
        formulas.setdefault((parts[index + 1], parts[index + 2]), []).append(entry["module"])
    for (formula, version), owned in sorted(formulas.items()):
        source = brew_formula_source(formula, env)
        if not source:
            omissions.append(f"{formula}: no source url in the installed formula")
            continue
        destination = output / "sources" / "homebrew" / f"{formula}-{version}"
        destination.mkdir(parents=True, exist_ok=True)
        url = source["url"]
        try:
            if source["checksum"]:
                archive = destination / Path(url.split("?")[0]).name
                download(url, archive, "sha256", source["checksum"])
            else:
                archive = destination / f"{formula}-{version}.tar.gz"
                archive_git_source(url, archive, git_work,
                                   revision=source["revision"], tag=source["tag"],
                                   prefix=f"{formula}-{version}")
        except (OSError, CollectError) as exc:
            omissions.append(f"{formula}: {exc}")
            continue
        files = [archive]
        formula_copy = destination / f"{formula}.json"
        formula_copy.write_text(source["info"], encoding="utf-8")
        files.append(formula_copy)
        record = {"id": f"homebrew:{formula}@{version}", "manager": "homebrew",
                  "package": formula, "version": version, "modules": sorted(owned),
                  "source_urls": [url], "files": {}}
        record_files(record, output, files)
        records.append(record)
    if system_modules:
        records.append({"id": "system:macos-sdk", "manager": "system", "package": "macOS SDK",
                        "version": platform.mac_ver()[0] or "unknown",
                        "modules": sorted(set(system_modules)), "source_urls": [], "files": {},
                        "note": "Provided by macOS (SDK stubs) and linked dynamically; not redistributed with the package."})
    return records, omissions


# -------------------------------------------------------------- Windows (vcpkg)

def vcpkg_installed_packages(vcpkg_installed):
    base = Path(vcpkg_installed)
    # Manifest mode keeps the status file beside the triplet directories;
    # older layouts nested it inside the triplet directory itself.
    candidates = [base / "vcpkg" / "status", base.parent / "vcpkg" / "status"]
    status = next((candidate for candidate in candidates if candidate.is_file()), None)
    if status is None:
        raise CollectError(f"vcpkg status file not found: {candidates[0]}")
    packages = []
    current = {}
    for line in status.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if line == "---":
            if current.get("Package"):
                packages.append(current)
            current = {}
        elif ":" in line and not line.startswith("#"):
            key, _, value = line.partition(":")
            key = key.strip()
            if key == "Package" and current.get("Package"):
                packages.append(current)
                current = {}
            current[key] = value.strip()
    if current.get("Package"):
        packages.append(current)
    return packages


def vcpkg_git_sha(vcpkg_root):
    result = run(["git", "-C", str(vcpkg_root), "rev-parse", "HEAD"], check=False, timeout=120)
    return result.stdout.strip() if result.returncode == 0 else "unknown"


def port_fetches_source(port):
    """True when a vcpkg port downloads an upstream archive.

    Helper ports such as vcpkg-cmake or pkgconf install their own contents and
    never produce a download, so a missing archive is not an omission there.
    """
    portfile = Path(port) / "portfile.cmake"
    if not portfile.is_file():
        return False
    text = portfile.read_text(encoding="utf-8", errors="replace")
    return bool(re.search(
        r"vcpkg_(?:from_github|from_gitlab|from_bitbucket|from_git|from_url|download_distfile|from_azure)",
        text, re.I))


def port_source_keys(port, name):
    """Names that vcpkg may use for a port's downloaded archive.

    vcpkg names downloads after the upstream project, not the port: libogg
    fetches ogg-1.3.5.tar.gz, fastfeat fetches the vmaf tree, and
    vcpkg-tool-meson fetches meson-*.tar.gz.
    """
    keys = {name.lower()}
    portfile = Path(port) / "portfile.cmake"
    if portfile.is_file():
        text = portfile.read_text(encoding="utf-8", errors="replace")
        for _, repository in re.findall(r"REPO\s+([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)", text):
            keys.add(repository.lower())
        for url in re.findall(r'"(https?://[^"$]+)"', text):
            base = re.sub(r"\.(?:tar\.(?:gz|xz|bz2)|tgz|zip)$", "", url.rstrip("/").split("/")[-1], flags=re.I)
            if base:
                keys.add(base.lower())
    return {key for key in keys if len(key) >= 3}


def vcpkg_download_plan(common, scratch_install, manifest_root, env, attempts=4):
    """Run vcpkg's download-only plan, retrying transient download failures.

    The plan also fetches tool dependencies (for example CMake) into
    <downloads-root>/tools. A transient 5xx from GitHub aborts the entire plan
    and starves every later port of its source archive, so retry while keeping
    the already-downloaded files.
    """
    result = None
    for option in (f"--x-install-root={scratch_install}", f"--install-root={scratch_install}"):
        unknown_option = False
        for attempt in range(1, attempts + 1):
            result = run([*common, option], cwd=manifest_root, check=False, timeout=5400, env=env)
            if result.returncode == 0:
                return result
            output = (result.stdout or "").lower()
            if any(token in output for token in ("unknown option", "unrecognized", "invalid option", "unknown argument")):
                unknown_option = True
                break
            if attempt < attempts:
                time.sleep(15 * attempt)
        if not unknown_option:
            return result
    return result


def collect_windows(output, vcpkg_root, vcpkg_installed, manifest_root, triplet):
    records = []
    omissions = []
    packages = vcpkg_installed_packages(vcpkg_installed)
    downloads = output / "sources" / "vcpkg" / "downloads"
    downloads.mkdir(parents=True, exist_ok=True)
    buildtrees = output / "work" / "vcpkg-buildtrees"
    buildtrees.mkdir(parents=True, exist_ok=True)
    # Reuse tools (CMake, 7zip, ...) already fetched for the build step so the
    # planning pass does not depend on re-downloading them from GitHub.
    tools_cache = Path(vcpkg_root) / "downloads" / "tools"
    if tools_cache.is_dir() and not (downloads / "tools").exists():
        shutil.copytree(tools_cache, downloads / "tools", dirs_exist_ok=True)
    # An already-installed tree makes vcpkg skip downloading sources, so point
    # it at a scratch install root to force a full download plan.
    scratch_install = output / "work" / "vcpkg-install-root"
    scratch_install.mkdir(parents=True, exist_ok=True)
    common = [str(Path(vcpkg_root) / "vcpkg.exe"), "install", "--only-downloads",
              "--binarysource=clear",
              f"--x-downloads-root={downloads}", f"--x-buildtrees-root={buildtrees}",
              f"--triplet={triplet}", f"--x-manifest-root={manifest_root}"]
    # A populated binary cache lets vcpkg skip ports entirely, including their
    # source download, so clear it for this planning pass as well.
    env = dict(os.environ, VCPKG_BINARY_SOURCES="clear")
    result = vcpkg_download_plan(common, scratch_install, manifest_root, env)
    if result.returncode:
        omissions.append("vcpkg --only-downloads failed: " + result.stdout.strip()[:400])
    sha = vcpkg_git_sha(vcpkg_root)
    ports_root = Path(vcpkg_root) / "ports"
    missing_archives = []
    for package in packages:
        name = package["Package"]
        version = package.get("Version", "unknown")
        destination = output / "sources" / "vcpkg" / name
        destination.mkdir(parents=True, exist_ok=True)
        files = []
        port = ports_root / name
        if port.is_dir():
            files.extend(store_tree(output / "sources" / "vcpkg", port, destination / "port"))
        else:
            omissions.append(f"vcpkg {name}: no port directory")
        roots = [root for root in (downloads, Path(vcpkg_root) / "downloads", buildtrees.parent / "downloads")
                 if root.is_dir()]
        available = [a for root in roots for a in sorted(root.rglob("*")) if a.is_file()]
        keys = sorted(port_source_keys(port, name), key=len, reverse=True)
        matched = [a for a in available if a.name.lower().startswith(keys[0])]
        if not matched:
            matched = [a for a in available if any(key in a.name.lower() for key in keys)]
        for archive in matched:
            target = destination / "downloads" / archive.name
            target.parent.mkdir(parents=True, exist_ok=True)
            files.append(shutil.copy2(archive, target))
        if not matched and port_fetches_source(port) and not name.startswith("vcpkg-"):
            # vcpkg-* ports install build tools (make, meson, cmake helpers), not
            # libraries linked into the product; their recipe is archived above.
            omissions.append(f"vcpkg {name}: no downloaded source archive")
            missing_archives.append(name)
        record = {"id": f"vcpkg:{name}@{version}", "manager": "vcpkg", "package": name,
                  "version": version, "modules": [], "vcpkg_sha": sha, "files": {}}
        record_files(record, output, files)
        records.append(record)
    if missing_archives:
        omissions.append("vcpkg downloaded no archive for " + ", ".join(sorted(missing_archives))
                         + "; last output: " + result.stdout.strip()[-600:])
    return records, omissions


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--platform", required=True, choices=("linux", "macos", "windows"))
    parser.add_argument("--output", required=True)
    parser.add_argument("--source-dir", required=True)
    parser.add_argument("--install-root", required=True)
    parser.add_argument("--vcpkg-root")
    parser.add_argument("--vcpkg-installed")
    parser.add_argument("--manifest-root")
    parser.add_argument("--triplet", default="x64-windows-static")
    args = parser.parse_args(argv)
    output = Path(args.output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    install_root = Path(args.install_root).resolve()
    try:
        if args.platform == "windows":
            if not args.vcpkg_root or not args.vcpkg_installed:
                raise CollectError("--vcpkg-root and --vcpkg-installed are required on Windows")
            records, omissions = collect_windows(output, Path(args.vcpkg_root), Path(args.vcpkg_installed),
                                                 Path(args.manifest_root or "."), args.triplet)
            required = []
        else:
            pkg_config = os.environ.get("FFMPEG_PKG_CONFIG") or "pkg-config"
            binary = install_root / "bin" / "ffmpeg"
            configuration = build_configuration(binary, args.source_dir)
            features = features_from_buildconf(configuration)
            modules = required_modules(
                features,
                exists=lambda name: run([pkg_config, "--exists", name], check=False, timeout=60).returncode == 0)
            modules = collect_required(pkg_config, modules)
            resolved = resolve_modules(pkg_config, modules, install_root)
            required = [entry["module"] for entry in resolved]
            if args.platform == "linux":
                records, omissions = collect_linux(output, resolved)
            else:
                records, omissions = collect_macos(output, resolved)
    except CollectError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    covered = {module for record in records for module in record["modules"]}
    for module in required:
        if module not in covered:
            omissions.append(f"{module}: no collected package provides this module")
    inventory = {
        "schema": SCHEMA,
        "platform": args.platform,
        "complete": not omissions,
        "coverage": {
            "policy": "every statically linked external dependency ships its upstream source",
            "required": required,
            "provided": sorted(covered),
            "omissions": sorted(set(omissions)),
        },
        "packages": records,
    }
    (output / INVENTORY).write_text(json.dumps(inventory, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Collected {len(records)} package sources; omissions: {len(inventory['coverage']['omissions'])}")
    for omission in inventory["coverage"]["omissions"]:
        print(f"  - {omission}")
    return 0 if inventory["complete"] else 2


if __name__ == "__main__":
    sys.exit(main())
