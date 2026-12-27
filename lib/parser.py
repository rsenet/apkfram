#!/usr/bin/env python3
import fnmatch
import json
import os
import re
import zipfile

# settings.json / tools.json live at the project root, next to apkfram.py
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SETTINGS = os.path.join(ROOT, "settings.json")
TOOLS = os.path.join(ROOT, "tools.json")

# Bytes read at a time when scanning an inner file (assembly store, blobs, ...)
SCAN_CHUNK = 1024 * 1024


# Header of a .NET 9+ assembly store: "XABA" magic, then a little-endian version
# (format number, target ABI, 64-bit flag). Checking the version as well avoids
# random hits on the 4-byte magic alone in large native libraries.
STORE_HEADER = re.compile(rb"XABA([\x02-\x0f])\x00[\x01-\x04][\x00\x80]")

# Bytes kept between two chunks, so a pattern split across them is still found
SCAN_OVERLAP = 256


def file_contains(zipf, entry, regexes):
    """Tell whether a packaged file contains every given pattern

    :param zipf: the opened zipfile.ZipFile
    :param entry: path of the packaged file
    :param regexes: compiled bytes patterns, which must all be found
    """
    missing = list(regexes)

    with zipf.open(entry) as inner:
        tail = b""
        while missing:
            chunk = inner.read(SCAN_CHUNK)
            if not chunk:
                return False

            window = tail + chunk
            missing = [regex for regex in missing if not regex.search(window)]
            tail = window[-SCAN_OVERLAP:]

    return True


def find_match(rule, zipf, zip_file_list):
    """Return the first APK entry matching a detection rule, None otherwise

    :param rule: one entry from settings.json ({"file", "framework", "match"?, "pattern"?})
    :param zipf: the opened zipfile.ZipFile
    :param zip_file_list: cached zipf.namelist()
    """
    match = rule.get("match", "exact")
    target = rule["file"]

    # Exact path match (default, backward compatible)
    if match == "exact":
        return target if target in zip_file_list else None

    # Substring match on any entry path: ABI-agnostic, survives extra path prefixes
    if match == "contains":
        return next((entry for entry in zip_file_list if target in entry), None)

    regexes = []
    if "pattern" in rule:
        regexes.append(re.compile(re.escape(rule["pattern"].encode())))

    # .NET assembly store, whatever the name of the file holding it
    if match == "assembly_store":
        regexes.append(STORE_HEADER)

    # Content scan: look for a byte pattern inside a packaged file
    elif match != "scan" or not regexes:
        return None

    # "file" may be a glob here ("*" also matches "/")
    for entry in zip_file_list:
        if fnmatch.fnmatchcase(entry, target) and file_contains(zipf, entry, regexes):
            return entry

    return None


def store_format(zipf, entry):
    """Return the format number written in an assembly store header, as a string

    :param zipf: the opened zipfile.ZipFile
    :param entry: path of the packaged assembly store
    """
    with zipf.open(entry) as inner:
        tail = b""
        while True:
            chunk = inner.read(SCAN_CHUNK)
            if not chunk:
                return None

            window = tail + chunk
            header = STORE_HEADER.search(window)
            if header:
                return str(header.group(1)[0])
            tail = window[-SCAN_OVERLAP:]


def match_version(rule, zipf, entry):
    """Deduce the major framework version from a matched container, if possible

    :param rule: the matching rule, with an optional "version": either a string,
                 or a dict "assembly store format number" -> version
    :param zipf: the opened zipfile.ZipFile
    :param entry: path of the matched file
    """
    version = rule.get("version")
    if isinstance(version, dict):
        return version.get(store_format(zipf, entry))

    return version


def has_compressed_dlls(apk_path):
    """Tell whether an APK holds individual .NET DLLs that are compressed (XALZ header)

    :param apk_path: Full path to the APK
    """
    with zipfile.ZipFile(apk_path) as zipf:
        for entry in zipf.namelist():
            if entry.startswith("assemblies/") and entry.endswith(".dll"):
                with zipf.open(entry) as dll:
                    if dll.read(4) == b"XALZ":
                        return True

    return False


def scan_apk(apk_path):
    """Scan an APK and return, per framework, its score and matched signals

    :param apk_path: Full path to the APK
    :return: dict framework -> {"score": int, "signals": [matched files],
             "version": major version or None, "version_source": matched file or None}
    """
    result = {}

    with open(SETTINGS, "r") as f:
        fram_dict = json.loads(f.read())

    zipf = zipfile.ZipFile(apk_path)
    zip_file_list = zipf.namelist()

    for frame_info in fram_dict:
        framework = frame_info["framework"]

        # Score each framework by its matching signals. A rule may carry a
        # "weight" so a decisive marker outranks ambiguous ones shared by
        # several frameworks (e.g. the .NET assembly store used by both
        # Xamarin and .NET MAUI).
        matched = find_match(frame_info, zipf, zip_file_list)
        if matched:
            entry = result.setdefault(framework, {
                "score": 0, "signals": [], "version": None, "version_source": None})
            entry["score"] += frame_info.get("weight", 1)
            entry["signals"].append(matched)

            if entry["version"] is None:
                entry["version"] = match_version(frame_info, zipf, matched)
                if entry["version"]:
                    entry["version_source"] = matched

    return result


def parse_apk(apk_path):
    """Parse APK to identify the Framework used

    :param apk_path: Full path to the APK
    :return: dict framework -> score
    """
    return {fw: info["score"] for fw, info in scan_apk(apk_path).items()}


def print_tools(framework):
    """Print the tools needed to read the source code of a given framework

    :param framework: the detected framework name
    """
    try:
        with open(TOOLS, "r") as f:
            tools = json.loads(f.read())
    except (OSError, ValueError):
        return

    info = tools.get(framework)
    if not info:
        print("    No tooling reference available for this framework yet")
        return

    if info.get("source"):
        print("[*] Source code location: %s" % info["source"])

    if info.get("note"):
        print("[*] Note: %s" % info["note"])

    print("[*] Tools to read the source code:")
    for tool in info.get("tools", []):
        print("     - %-22s %s" % (tool["name"], tool.get("ref", "")))


def get_result(apk_path, verbose=False):
    """Get best result

    :param apk_path: Full path to the APK
    :param verbose: also print detected signals and the reversing toolkit
    """
    apk_scan = scan_apk(apk_path)

    if apk_scan:
        # Highest total weight wins; framework name only breaks ties
        best = max(apk_scan.items(), key=lambda t: (t[1]["score"], t[0]))
        framework = best[0]
        print("[!] %s seems to be the best answer" % framework)

        if best[1]["version"]:
            print("[*] Version: %s %s (deduced from %s)"
                  % (framework, best[1]["version"], best[1]["version_source"]))

        if has_compressed_dlls(apk_path):
            print("[*] Compressed DLLs: use xamarin-decompress before ILSpy")

        if verbose:
            print("[*] Signals matched: %s" % ", ".join(best[1]["signals"]))
            print_tools(framework)

    else:
        print("[!] No framework detected")

        # Split APKs ship native libraries (and .NET assemblies) separately
        with zipfile.ZipFile(apk_path) as zipf:
            if not any(entry.startswith("lib/") for entry in zipf.namelist()):
                print("[*] No native library in this APK. If the app is distributed as "
                      "split APKs, also check split_config.<abi>.apk")

        if verbose:
            print("[*] Likely a native app (Java/Kotlin). Tools: jadx, apktool, Ghidra")
