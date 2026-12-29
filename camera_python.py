"""
camera_python.py - Phân loại "mạch điện tử" bằng webcam (bản Python/OpenCV)
Smart E-Bin - đồ án Môi trường, ĐH Khoa học Huế

Chức năng:
  - Mở webcam, phân loại theo heuristic màu sắc + mật độ cạnh (giống trang HTML cũ)
  - Thu thập ảnh mẫu vào dataset/mach và dataset/khong_phai
  - Huấn luyện hồi quy logistic trên 10 đặc trưng, lưu/đọc dataset/model.json
    (tương thích định dạng với trang HTML cũ)

Phím tắt khi cửa sổ video đang mở:
  1  : lưu khung hiện tại làm mẫu MẠCH
  2  : lưu khung hiện tại làm mẫu KHÔNG PHẢI MẠCH
  t  : huấn luyện từ thư mục dataset/ và lưu model.json
  c  : bỏ mô hình (quay lại dùng heuristic)
  m  : ẩn/hiện lớp phủ thông tin
  q / ESC : thoát

Cách chạy:
  python camera_python.py            # camera index 0
  python camera_python.py 1          # camera index 1
"""

import os
import sys
import time
import json
import datetime
import threading

import cv2
import numpy as np

try:
    import paho.mqtt.client as mqtt
except Exception:
    mqtt = None  # chi can khi chay che do --mqtt

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

# ----------------------- CẤU HÌNH -----------------------
AW, AH = 320, 240          # kích thước khung phân tích (giống trang HTML)
REGION_FRAC = 0.62         # chỉ lấy vùng giữa khung
PCB_FULL = 0.35            # tỉ lệ pixel màu PCB cho điểm tối đa
DET_FULL = 0.12            # tỉ lệ pixel cạnh mạnh cho điểm tối đa
GOLD_FULL = 0.05

W_PCB, W_DET, W_GOLD = 0.45, 0.45, 0.10
T_LOW, T_HIGH = 40, 60     # ngưỡng "có thể" và "mạch điện tử"

# ----------------------- MQTT (che do camera phuc vu ESP32) -----------------------
MQTT_HOST = "localhost"
MQTT_PORT = 1883
CAM_BIN_ID = "ebin-01"
MQTT_TOPIC_CAM_REQ = f"ebin/{CAM_BIN_ID}/cam_req"
MQTT_TOPIC_CAM = f"ebin/{CAM_BIN_ID}/cam"
MQTT_TOPIC_CAM_STATUS = f"ebin/{CAM_BIN_ID}/cam_status"

HERE = os.path.dirname(os.path.abspath(__file__))
DATASET = os.path.join(HERE, "dataset")
DIR_MACH = os.path.join(DATASET, "mach")
DIR_OTHER = os.path.join(DATASET, "khong_phai")
MODEL_PATH = os.path.join(DATASET, "model.json")

FEAT_NAMES = ["xanh la", "xanh duong", "toi", "dong/vang", "da tay",
              "mat do canh", "canh loi giua", "do sang", "ba hoa TB", "ba hoa lech"]


# ----------------------- TRÍCH ĐẶC TRƯNG -----------------------
def region_of(w, h):
    """Vùng giữa khung, dùng quy tắc làm tròn giống Math.round trong HTML."""
    js_round = lambda value: int(np.floor(value + 0.5))
    rw = js_round(w * REGION_FRAC)
    rh = js_round(h * REGION_FRAC)
    x0 = js_round((w - rw) / 2)
    y0 = js_round((h - rh) / 2)
    return x0, y0, rw, rh


def classify(img_bgr):
    """Port the legacy HTML classifier and return its score and feature vector."""
    H, W = img_bgr.shape[:2]
    x0, y0, w, h = region_of(W, H)
    rgb = img_bgr[:, :, ::-1].astype(np.float64)
    red, green_channel, blue_channel = rgb[:, :, 0], rgb[:, :, 1], rgb[:, :, 2]
    maximum = np.maximum(np.maximum(red, green_channel), blue_channel)
    minimum = np.minimum(np.minimum(red, green_channel), blue_channel)
    delta = maximum - minimum

    hue = np.zeros((H, W), dtype=np.float64)
    chromatic = delta != 0
    red_max = chromatic & (maximum == red)
    green_max = chromatic & ~red_max & (maximum == green_channel)
    blue_max = chromatic & ~red_max & ~green_max
    hue[red_max] = 60 * np.fmod(
        (green_channel[red_max] - blue_channel[red_max]) / delta[red_max], 6
    )
    hue[green_max] = 60 * (
        (blue_channel[green_max] - red[green_max]) / delta[green_max] + 2
    )
    hue[blue_max] = 60 * (
        (red[blue_max] - green_channel[blue_max]) / delta[blue_max] + 4
    )
    hue[hue < 0] += 360
    value = maximum / 255
    saturation = np.divide(delta, maximum, out=np.zeros_like(delta), where=maximum != 0)

    roi = np.s_[y0:y0 + h, x0:x0 + w]
    roi_hue, roi_sat, roi_val = hue[roi], saturation[roi], value[roi]
    is_green = (
        (roi_hue >= 60) & (roi_hue <= 170) & (roi_sat >= 0.20) & (roi_val >= 0.08)
    )
    is_blue = (
        (~is_green) & (roi_hue > 175) & (roi_hue <= 255)
        & (roi_sat >= 0.22) & (roi_val >= 0.08)
    )
    is_dark = (~is_green) & (~is_blue) & (roi_val <= 0.22) & (roi_sat <= 0.65)
    is_gold = (
        (roi_hue >= 18) & (roi_hue <= 52) & (roi_sat >= 0.45) & (roi_val >= 0.45)
    )
    is_skin = (
        (roi_hue >= 5) & (roi_hue < 45) & (roi_sat >= 0.18)
        & (roi_sat <= 0.55) & (roi_val >= 0.40)
    )
    n_green, n_blue, n_dark = int(is_green.sum()), int(is_blue.sum()), int(is_dark.sum())
    n_gold, n_skin = int(is_gold.sum()), int(is_skin.sum())
    N = w * h

    gray = (
        red * 0.299 + green_channel * 0.587 + blue_channel * 0.114
    ).astype(np.float32).astype(np.float64)
    roi_gray = gray[roi]
    gx = np.abs(roi_gray[1:-1, 2:] - roi_gray[1:-1, :-2])
    gy = np.abs(roi_gray[2:, 1:-1] - roi_gray[:-2, 1:-1])
    mag = gx + gy
    inner = max(1, (w - 2) * (h - 2))
    edges = int((mag > 60).sum())

    js_round = lambda value: int(np.floor(value + 0.5))
    cw, ch = js_round(w * 0.40), js_round(h * 0.40)
    cx0, cy0 = js_round((w - cw) / 2), js_round((h - ch) / 2)
    core = mag[cy0:cy0 + ch - 2, cx0:cx0 + cw - 2]
    c_edges = int((core > 60).sum())
    edge_core = c_edges / max(1, core.size)

    pcb_raw = (n_green + n_blue + 0.45 * n_dark) / N
    gold_raw = n_gold / N
    det_raw = edges / inner
    blur = float(mag.sum(dtype=np.float64) / inner)

    pcb_n = min(1.0, pcb_raw / PCB_FULL)
    det_n = min(1.0, det_raw / DET_FULL)
    gold_n = min(1.0, gold_raw / GOLD_FULL)
    wsum = W_PCB + W_DET + W_GOLD
    score = 100.0 * (W_PCB * pcb_n + W_DET * det_n + W_GOLD * gold_n) / wsum

    val_mean = float(roi_val.mean())
    sat_mean = float(roi_sat.mean())
    sat_std = float(roi_sat.std())

    warn = ""
    if val_mean < 0.10:
        warn = "Thiếu sáng"
    elif blur < 10:
        warn = "Ảnh mờ / quá ít chi tiết"

    feat = [n_green / N, n_blue / N, n_dark / N, gold_raw, n_skin / N,
            det_raw, edge_core, val_mean, sat_mean, sat_std]

    return {
        "score": float(np.clip(score, 0, 100)),
        "pcb_pct": pcb_raw * 100, "gold_pct": gold_raw * 100,
        "det_pct": det_raw * 100, "brightness": val_mean * 100,
        "blur": blur, "warn": warn, "feat": feat,
    }


# ----------------------- MÔ HÌNH (hồi quy logistic) -----------------------
def predict_proba(model, x):
    z = model["b"]
    for k in range(len(model["w"])):
        z += model["w"][k] * ((x[k] - model["mean"][k]) / model["std"][k])
    z = max(-30.0, min(30.0, z))
    return 1.0 / (1.0 + np.exp(-z))


def fit_logreg(X, Y, idxs, epochs=2500, lr=0.30, l2=0.002):
    X = np.asarray(X, dtype=np.float64)
    Y = np.asarray(Y, dtype=np.float64)
    idxs = np.asarray(idxs)
    d = X.shape[1]
    mean = X[idxs].mean(axis=0)
    std = X[idxs].std(axis=0) + 1e-6
    w = np.zeros(d)
    b = 0.0
    for _ in range(epochs):
        z = b + ((X[idxs] - mean) / std) @ w
        p = 1.0 / (1.0 + np.exp(-z))
        err = p - Y[idxs]
        grad_w = ((X[idxs] - mean) / std).T @ err / len(idxs) + l2 * w
        grad_b = err.mean()
        w -= lr * grad_w
        b -= lr * grad_b
    return {"w": w.tolist(), "b": float(b), "mean": mean.tolist(),
            "std": std.tolist(), "d": d}


def verdict_word(score, warn):
    if score >= T_HIGH and not warn:
        return "MACH DIEN TU"
    if score >= T_LOW and not warn:
        return "CO THE LA MACH"
    return "KHONG PHAI MACH"


# ----------------------- ẢNH (đọc/ghi an toàn unicode) -----------------------
def imread_unicode(path):
    data = np.fromfile(path, dtype=np.uint8)
    return cv2.imdecode(data, cv2.IMREAD_COLOR)


def imwrite_unicode(path, img):
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 85])
    if ok:
        buf.tofile(path)
    return ok


def features_of_file(path):
    img = imread_unicode(path)
    if img is None:
        return None
    h, w = img.shape[:2]
    if w > 320:
        img = cv2.resize(img, (320, int(round(h * 320 / w))))
    return classify(img)["feat"]


# ----------------------- HUẤN LUYỆN -----------------------
def train_from_dataset():
    X, Y = [], []
    for folder, label in ((DIR_MACH, 1), (DIR_OTHER, 0)):
        if not os.path.isdir(folder):
            continue
        for name in sorted(os.listdir(folder)):
            if not name.lower().endswith((".jpg", ".jpeg", ".png")):
                continue
            f = features_of_file(os.path.join(folder, name))
            if f is not None:
                X.append(f)
                Y.append(label)

    n_b = sum(Y)
    n_o = len(Y) - n_b
    print(f"[train] doc duoc {len(X)} anh (mach={n_b}, khong phai={n_o})")
    if len(X) < 8 or n_b < 3 or n_o < 3:
        print("[train] CHUA DU ANH: can toi thieu 3 anh moi loai va tong >= 8 "
              "(khuyen nghi 50-150 anh moi loai).")
        return None

    idx = list(range(len(X)))
    rng = np.random.default_rng()
    rng.shuffle(idx)
    n_test = max(1, int(round(len(idx) * 0.25)))
    test_idx, train_idx = idx[:n_test], idx[n_test:]

    m = fit_logreg(X, Y, train_idx)
    acc_t = sum((predict_proba(m, X[i]) >= 0.5) == bool(Y[i]) for i in test_idx) / len(test_idx)
    acc_r = sum((predict_proba(m, X[i]) >= 0.5) == bool(Y[i]) for i in train_idx) / len(train_idx)
    m.update({
        "nTrain": len(train_idx), "nTest": len(test_idx),
        "acc": round(100 * acc_t), "accTrain": round(100 * acc_r),
        "nMach": n_b, "nOther": n_o,
        "trainedAt": datetime.datetime.now().isoformat(timespec="milliseconds"),
    })
    try:
        with open(MODEL_PATH, "w", encoding="utf-8") as fh:
            json.dump(m, fh)
        print(f"[train] DUNG: hoc {len(train_idx)} anh, kiem tra {len(test_idx)} anh -> "
              f"dung {m['acc']}% (hoc {m['accTrain']}%). Da luu {MODEL_PATH}")
    except Exception as e:
        print("[train] khong luu duoc model.json:", e)
    return m


def load_model():
    try:
        with open(MODEL_PATH, "r", encoding="utf-8") as fh:
            m = json.load(fh)
        if m and "w" in m:
            print(f"[model] da nap model.json (hoc {m.get('nTrain','?')} anh, "
                  f"dung {m.get('acc','?')}%)")
            return m
    except FileNotFoundError:
        pass
    except Exception as e:
        print("[model] loi doc model.json:", e)
    print("[model] chua co mo hinh - dang dung heuristic")
    return None


# ----------------------- VẼ -----------------------
def draw_overlay(frame, res, model, show_info):
    """Vẽ khung ROI + kết quả lên ảnh gốc (kích thước tùy ý)."""
    Hh, Ww = frame.shape[:2]
    x0, y0, w, h = region_of(Ww, Hh)
    cv2.rectangle(frame, (x0, y0), (x0 + w, y0 + h), (200, 200, 200), 1)

    score = res["score"]
    warn = res["warn"]
    if model is not None:
        score = predict_proba(model, res["feat"]) * 100.0
        word = "MACH DIEN TU" if score >= T_HIGH else "KHONG PHAI MACH"
    else:
        word = verdict_word(score, warn)

    if warn:
        color = (0, 165, 255)  # cam = cảnh báo
        head = warn
    elif score >= T_HIGH:
        color = (0, 200, 0)    # xanh lá = mạch
        head = word
    elif score >= T_LOW:
        color = (0, 200, 255)  # vàng = có thể
        head = word
    else:
        color = (0, 0, 255)    # đỏ = không phải
        head = word

    cv2.rectangle(frame, (0, 0), (Ww, 34), (0, 0, 0), -1)
    cv2.putText(frame, f"{head}  {score:4.0f}%", (8, 24),
                cv2.FONT_HERSHEY_SIMPLEX, 0.7, color, 2)
    cv2.rectangle(frame, (0, 34), (int(Ww * score / 100), 42), color, -1)

    if show_info:
        lines = [
            f"heuristic={'OFF' if model is not None else 'ON '}   model={'ON' if model else 'OFF'}",
            f"PCB {res['pcb_pct']:4.1f}%  vang {res['gold_pct']:4.1f}%  canh {res['det_pct']:4.1f}%",
            f"sang {res['brightness']:3.0f}%  net {res['blur']:5.1f}   nguong {T_LOW}/{T_HIGH}",
        ]
        for i, t in enumerate(lines):
            cv2.putText(frame, t, (8, 60 + i * 18),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.5, (230, 230, 230), 1)
    return frame


# ----------------------- MAIN -----------------------
def pick_camera_index(arguments=None):
    """Ưu tiên: index truyền tay > camera có tên chứa 'USB' > index 0."""
    arguments = sys.argv[1:] if arguments is None else arguments
    if arguments:
        return int(arguments[0])
    try:
        from pygrabber.dshow_graph import FilterGraph
        names = FilterGraph().get_input_devices()
        for i, n in enumerate(names):
            if "usb" in n.lower():
                print(f"[camera] tu chon USB Camera: index {i} ({n})")
                return i
        print(f"[camera] khong thay ten chua 'USB', dung index 0. Danh sach: {names}")
    except Exception as e:
        print("[camera] khong doc duoc ten camera (pygrabber):", e)
    return 0


def main():
    # --mqtt : chay che do cam bien dich vu ESP32 (khong hien thi cua so)
    if len(sys.argv) > 1 and sys.argv[1] == "--mqtt":
        cam_index = int(sys.argv[2]) if len(sys.argv) > 2 else 0
        run_mqtt_mode(cam_index)
        return

    cam_index = pick_camera_index()
    os.makedirs(DIR_MACH, exist_ok=True)
    os.makedirs(DIR_OTHER, exist_ok=True)

    cap = cv2.VideoCapture(cam_index, cv2.CAP_DSHOW)
    cap.set(cv2.CAP_PROP_FRAME_WIDTH, 1280)
    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 720)
    if not cap.isOpened():
        print(f"Khong mo duoc camera index {cam_index}.")
        return
    print(f"Camera {cam_index} da mo. Cua so video: 1=luu MACH, 2=luu KHONG PHAI, "
          f"t=Huan luyen, c=Bo mo hinh, m=An/hien info, q=Thoat")

    model = load_model()
    show_info = True
    counts = {"mach": len(os.listdir(DIR_MACH)) if os.path.isdir(DIR_MACH) else 0,
              "khong_phai": len(os.listdir(DIR_OTHER)) if os.path.isdir(DIR_OTHER) else 0}
    last_t = 0.0
    fps = 0.0

    def save_sample(kind):
        stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        folder = DIR_MACH if kind == "mach" else DIR_OTHER
        counts[kind] += 1
        name = f"{kind}_{stamp}_{counts[kind]}.jpg"
        path = os.path.join(folder, name)
        full = frame.copy()
        fh, fw = full.shape[:2]
        if fw > 800:
            full = cv2.resize(full, (800, int(round(fh * 800 / fw))))
        imwrite_unicode(path, full)
        print(f"[mau] da luu {os.path.relpath(path, HERE)}  (mach={counts['mach']}, "
              f"khong phai={counts['khong_phai']})")

    while True:
        ok, frame = cap.read()
        if not ok:
            print("Mat tin hieu camera.")
            break

        small = cv2.resize(frame, (AW, AH))
        res = classify(small)

        now = time.time()
        if now - last_t >= 1.0:
            fps = 0 if last_t == 0 else 1.0 / (now - last_t)
            last_t = now

        view = draw_overlay(frame, res, model, show_info)
        cv2.putText(view, f"{fps:4.1f} fps   mau: mach {counts['mach']} / khac {counts['khong_phai']}",
                    (8, view.shape[0] - 10), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (180, 180, 180), 1)
        cv2.imshow("Smart E-Bin - Phan loai mach dien tu", view)

        key = cv2.waitKey(1) & 0xFF
        if key in (ord("q"), 27):
            break
        elif key == ord("1"):
            save_sample("mach")
            print(f"   -> ket qua hien tai: {res['score']:.0f}%")
        elif key == ord("2"):
            save_sample("khong_phai")
            print(f"   -> ket qua hien tai: {res['score']:.0f}%")
        elif key == ord("t"):
            m = train_from_dataset()
            if m is not None:
                model = m
        elif key == ord("c"):
            model = None
            print("[model] da bo mo hinh - quay lai heuristic")
        elif key == ord("m"):
            show_info = not show_info

    cap.release()
    cv2.destroyAllWindows()


if __name__ == "__main__":
    main()
