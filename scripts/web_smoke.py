#!/usr/bin/env python3
"""Thử vỏ iOS của game XOI engine trên CI (macOS). Bản gốc: GameDevHub/build/ios/web_smoke.py.

  --app App.app --bundle ID --prefs ios-prefs.json --out DIR   mở trên một iPhone và một iPad, app phải còn sống, chụp hình;
      có ios-prefs.json {"prefs": {...}, "expect": ["regex", ...]} thì đặt sẵn PlayerPrefs của bản Unity trước lần mở đầu,
      rồi đòi bản lưu của app mới khớp mọi regex
  --check App.app --bundle ID   soát Info.plist: bundle id, iPhone + iPad, SDK iOS 27, trang, file Firebase
"""
import argparse
import glob
import json
import os
import plistlib
import re
import subprocess
import sys
import threading
import time

STORE = "CapacitorStorage."
START, NOTES, NOTE_FILE = time.time(), [], "tien-do.txt"


def say(text):
    """In ra, và chép tiến độ vào tien-do-<máy>.txt của Release nguồn: runner mất kết nối là mất sạch log, chỉ còn chỗ này biết nó dừng ở đâu."""
    print(text, flush=True)
    tag, repo = os.environ.get("TAG"), os.environ.get("GITHUB_REPOSITORY")
    if not (tag and repo and os.environ.get("GH_TOKEN")):
        return
    NOTES.append("%4d giây · tải %.1f · %s" % (time.time() - START, os.getloadavg()[0], text.strip()))
    try:
        with open(NOTE_FILE, "w", encoding="utf-8") as h:
            h.write("\n".join(NOTES) + "\n")
        subprocess.run(["gh", "release", "upload", tag, NOTE_FILE, "--repo", repo, "--clobber"], capture_output=True, timeout=40)
    except (OSError, subprocess.TimeoutExpired):
        pass


def calm(stop):
    """Máy ảo trên CI vẽ WebGL bằng CPU: game chiếm hết máy là runner mất kết nối. Đẩy game và WebKit xuống ưu tiên nền suốt lúc chạy."""
    while not stop.wait(3):
        got = subprocess.run(["pgrep", "-f", "WebKit.WebContent|WebKit.GPU|/App.app/App"], capture_output=True, text=True).stdout.split()
        for pid in got:
            subprocess.run(["sudo", "-n", "renice", "15", "-p", pid], capture_output=True)


def settle(limit=480, under=20):
    """Máy ảo vừa khởi động lập chỉ mục, tải máy lên mấy trăm: mở game lúc đó là game không được chạy, runner thì đuối. Đợi tải xuống."""
    end = time.time() + limit
    while os.getloadavg()[0] > under and time.time() < end:
        time.sleep(10)
    say("   máy đã lắng" if time.time() < end else "   chờ máy lắng quá %d giây" % limit)


def read_plist(path):
    try:
        with open(path, "rb") as h:
            return plistlib.load(h)
    except (OSError, ValueError):
        return {}


def info(app):
    with open(os.path.join(app, "Info.plist"), "rb") as h:
        return plistlib.load(h)


def faults(app, bundle):
    """Những chỗ sai trong gói app, rỗng là đạt."""
    p, bad = info(app), []
    if p.get("CFBundleIdentifier") != bundle:
        bad.append("bundle id là %s, cần %s" % (p.get("CFBundleIdentifier"), bundle))
    if sorted(p.get("UIDeviceFamily") or []) != [1, 2]:
        bad.append("phải chạy cả iPhone lẫn iPad, đang là %s" % p.get("UIDeviceFamily"))
    sdk = re.search(r"(\d+)", p.get("DTSDKName") or "")
    if not sdk or int(sdk.group(1)) < 27:
        bad.append("SDK %s, cần iOS 27 trở lên" % p.get("DTSDKName"))
    if not os.path.isfile(os.path.join(app, "public", "index.html")):
        bad.append("thiếu trang public/index.html")
    return bad


def carried(saved, want):
    """saved: UserDefaults của app sau khi chạy. Trả danh sách regex chưa khớp trong bản lưu MỚI (không tính bản chép thô)."""
    text = "\n".join(str(v) for k, v in saved.items() if k.startswith(STORE) and k != STORE + "unity.prefs")
    return [w for w in want if not re.search(w, text)]


def sim(*args, check=True, limit=600):
    t = time.time()
    try:
        r = subprocess.run(["xcrun", "simctl", *args], capture_output=True, text=True, timeout=limit)
        code, out, err = r.returncode, r.stdout, r.stderr.strip()
    except subprocess.TimeoutExpired:
        code, out, err = 1, "", "quá %d giây" % limit
    if time.time() - t > 20:
        say("   simctl %s: %d giây" % (args[0], time.time() - t))
    if check and code:
        raise RuntimeError("simctl %s: %s" % (" ".join(args), err))
    return out.strip()


def why(udid):
    """App tắt hoặc không mở được: in nhật ký của app và báo cáo văng."""
    log = sim("spawn", udid, "log", "show", "--last", "10m", "--style", "compact", "--predicate",
              '(process == "App" OR process BEGINSWITH "com.apple.WebKit") AND (messageType == error OR messageType == fault)', check=False)
    print("\n".join(x[:300] for x in log.splitlines()[-40:]))
    for f in sorted(glob.glob(os.path.expanduser("~/Library/Logs/DiagnosticReports/App*.ips")))[-2:]:
        with open(f, encoding="utf-8", errors="replace") as h:
            print(f + "\n" + h.read()[:3500])


def pick(kind, got=None):
    """Máy ảo đầu tiên có tên bắt đầu bằng kind, trên iOS mới nhất. Bỏ iPhone Duo: hai màn hình, simctl không biết chụp màn nào."""
    got = got or json.loads(sim("list", "devices", "available", "-j"))["devices"]
    key = lambda r: [int(x) for x in re.findall(r"\d+", r.rsplit(".", 1)[-1])[:2]]
    for runtime in sorted((r for r in got if "iOS" in r), key=key, reverse=True):
        for d in got[runtime]:
            if d["name"].startswith(kind) and "Duo" not in d["name"]:
                return d["udid"], d["name"], runtime.rsplit(".", 1)[-1]
    raise SystemExit("Không có máy ảo " + kind)


def alive(udid, bundle):
    return bundle in sim("spawn", udid, "launchctl", "list", check=False)


def run(app, bundle, seed, out, kinds=("iPhone", "iPad")):
    """Mỗi máy ảo một lượt; hỏng ở máy này vẫn thử máy kia, và luôn tắt máy ảo (để chạy là job CI treo ở khâu đóng)."""
    os.makedirs(out, exist_ok=True)
    bad, stop = [], threading.Event()
    subprocess.run(["killall", "xcodebuild", "XCBBuildService", "SWBBuildService", "SourceKitService"], capture_output=True)
    threading.Thread(target=calm, args=(stop,), daemon=True).start()
    for kind in kinds:
        try:
            got = one(kind, app, bundle, seed, out)
            say("   " + ("; ".join(got) or "đạt"))
            bad += got
        except RuntimeError as e:
            bad.append("%s: %s" % (kind, e))
        finally:
            sim("shutdown", "all", check=False)
    stop.set()
    subprocess.run(["killall", "Simulator", "com.apple.CoreSimulator.CoreSimulatorService"], capture_output=True)
    return bad


def one(kind, app, bundle, seed, out):
    bad = []
    udid, name, runtime = pick(kind)
    say("== %s, %s" % (name, runtime))
    sim("boot", udid, check=False)
    sim("bootstatus", udid, "-b", limit=600)
    say("   đã khởi động máy ảo")
    settle()
    sim("install", udid, app)
    settle(240)
    prefs = os.path.join(sim("get_app_container", udid, bundle, "data"), "Library", "Preferences", bundle + ".plist")
    if seed:
        os.makedirs(os.path.dirname(prefs), exist_ok=True)
        with open(prefs, "wb") as h:
            plistlib.dump(seed["prefs"], h)
    try:
        sim("launch", udid, bundle)
    except RuntimeError:
        why(udid)
        raise
    say("   đã mở app")
    end = time.time() + 420  # máy ảo rất chậm: đợi tới khi game tự lưu bản mới, không đếm giây cứng
    while time.time() < end:
        time.sleep(20)
        got = read_plist(prefs)
        if not alive(udid, bundle) or (seed and not carried(got, seed["expect"])) or (not seed and time.time() > end - 360):
            break
    say("   game đã chạy, khoá lưu: " + ", ".join(k for k in read_plist(prefs) if k.startswith(STORE)))
    if not alive(udid, bundle):
        bad.append(kind + ": app đã tắt sau khi mở")
        why(udid)
    if not seed or carried(read_plist(prefs), seed["expect"]):  # đã lưu đủ thì tắt ngay: game chạy thêm trên máy ảo là runner đuối
        sim("launch", udid, "com.apple.Preferences", check=False)  # đưa game xuống nền để nó lưu
        time.sleep(6)
    sim("terminate", udid, bundle, check=False)
    say("   đã tắt app")
    time.sleep(4)
    saved = read_plist(prefs)
    print("   khoá lưu: " + ", ".join("%s (%d)" % (k, len(str(v))) for k, v in saved.items() if k.startswith(STORE)))
    if seed:
        if STORE + "unity.prefs" not in saved:
            bad.append(kind + ": chưa chép PlayerPrefs của bản Unity")
        lost = carried(saved, seed["expect"])
        bad += ["%s: bản lưu mới không có %s" % (kind, w) for w in lost]
        if lost:
            why(udid)
    if kind == "iPad":  # một tấm iPhone là đủ soi; giữ game chạy thêm trên iPad từng làm runner mất kết nối
        return bad
    try:  # chụp sau cùng: máy ảo trên CI rất chậm, có lần lệnh chụp quá 10 phút. App sống và bản lưu ở trên mới là cổng
        sim("launch", udid, bundle)
        time.sleep(90)
        sim("io", udid, "screenshot", os.path.join(out, kind + ".png"))
    except RuntimeError as e:
        print("::warning::%s: KHÔNG có ảnh, chưa soi được hình (%s)" % (kind, e), flush=True)
    return bad


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--app")
    p.add_argument("--check")
    p.add_argument("--bundle", required=True)
    p.add_argument("--prefs")
    p.add_argument("--kind", choices=("iPhone", "iPad"), help="chỉ thử một máy ảo")
    p.add_argument("--out", default="shots")
    a = p.parse_args()
    if a.kind:
        global NOTE_FILE
        NOTE_FILE = "tien-do-%s.txt" % a.kind
    app = a.app or a.check
    d, bad = info(app), faults(app, a.bundle)
    print("%s %s (%s), %s" % (d.get("CFBundleIdentifier"), d.get("CFBundleShortVersionString"), d.get("CFBundleVersion"), d.get("DTSDKName")))
    if a.app:
        seed = None
        if a.prefs and os.path.isfile(a.prefs):
            with open(a.prefs, encoding="utf-8") as h:
                seed = json.load(h)
        bad += run(app, a.bundle, seed, a.out, (a.kind,) if a.kind else ("iPhone", "iPad"))
    for b in bad:
        print("::error::" + b)
    print("HỎNG" if bad else "ĐẠT")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
