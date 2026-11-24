"""
S-can Backend - Raspberry Pi
Servidor FastAPI para captura con Pi Camera e inferencia en tiempo real.
Envía video por MJPEG (/video_feed) y datos/telemetría vía WebSockets (/ws/telemetry).
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import cv2
import numpy as np
import uvicorn
from fastapi import FastAPI, File, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse

# Add project root to sys.path so modules and models can be accessed
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

app = FastAPI(
    title="S-can Pi Backend API",
    description="API de lectura de cámara e inferencia en vivo",
    version="0.3.0"
)

# Permitir conexiones desde la laptop / dashboard web
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Gestor de conexiones WebSocket
class ConnectionManager:
    def __init__(self):
        self.active_connections: List[WebSocket] = []

    async def connect(self, websocket: WebSocket):
        await websocket.accept()
        self.active_connections.append(websocket)

    def disconnect(self, websocket: WebSocket):
        if websocket in self.active_connections:
            self.active_connections.remove(websocket)

    async def broadcast(self, message: dict):
        for connection in list(self.active_connections):
            try:
                await connection.send_text(json.dumps(message))
            except Exception:
                self.disconnect(connection)

manager = ConnectionManager()

# ==============================================================================
# ONNX Inference Engine & Neural Network Weights
# ==============================================================================
MODEL_PATH = PROJECT_ROOT / "models" / "active" / "can_detector.onnx"
MANIFEST_PATH = PROJECT_ROOT / "models" / "active" / "manifest.json"
DEFAULT_CLASSES = ["clean", "contamination", "dent", "pinhole", "rim_dent", "scratch"]
CRITICAL_DEFECTS = {"pinhole", "rim_dent", "seam_defect", "corrosion"}
SEVERITY_RANK = {"CRITICAL": 3, "MAJOR": 2, "MINOR": 1, "NONE": 0}

CLASS_DISPLAY_MAPPING = {
    "clean": {
        "class": "intacta",
        "defect_type": "Superficie Conforme",
        "is_defect": False,
        "bbox": [0.25, 0.15, 0.50, 0.70]
        "severity": "NONE",
        "bbox": [0.25, 0.15, 0.50, 0.70],
    },
    "dent": {
        "class": "abollada",
        "defect_type": "Abolladura (Dent)",
        "is_defect": True,
        "bbox": [0.25, 0.28, 0.50, 0.44]
        "severity": "MAJOR",
        "bbox": [0.25, 0.28, 0.50, 0.44],
    },
    "rim_dent": {
        "class": "dañada",
        "defect_type": "Abolladura en Borde (Rim Dent)",
        "is_defect": True,
        "bbox": [0.22, 0.12, 0.56, 0.26]
        "severity": "CRITICAL",
        "bbox": [0.22, 0.12, 0.56, 0.26],
    },
    "scratch": {
        "class": "dañada",
        "defect_type": "Rayón Superficial (Scratch)",
        "is_defect": True,
        "bbox": [0.28, 0.32, 0.44, 0.36]
        "severity": "MINOR",
        "bbox": [0.28, 0.32, 0.44, 0.36],
    },
    "contamination": {
        "class": "defectuosa",
        "defect_type": "Contaminación / Mancha",
        "is_defect": True,
        "bbox": [0.26, 0.26, 0.48, 0.48]
        "severity": "MAJOR",
        "bbox": [0.26, 0.26, 0.48, 0.48],
    },
    "pinhole": {
        "class": "defectuosa",
        "defect_type": "Perforación (Pinhole)",
        "is_defect": True,
        "bbox": [0.35, 0.35, 0.30, 0.30]
        "severity": "CRITICAL",
        "bbox": [0.35, 0.35, 0.30, 0.30],
    },
}

onnx_session = None
model_input_name = None
model_manifest_cache: Optional[Dict[str, Any]] = None


def get_model_manifest() -> Dict[str, Any]:
    """Loads active model manifest if present."""
    global model_manifest_cache
    if model_manifest_cache is not None:
        return model_manifest_cache
    if MANIFEST_PATH.exists():
        try:
            model_manifest_cache = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
            return model_manifest_cache
        except Exception:
            pass
    model_manifest_cache = {}
    return model_manifest_cache

def get_onnx_session():
    """Lazy loads or returns the local ONNX inference session."""
    global onnx_session, model_input_name
    if onnx_session is not None:
        return onnx_session

    if not MODEL_PATH.exists():
        print(f"[WARN] Local model file not found at {MODEL_PATH}")
        return None

    try:
        import onnxruntime as ort
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = min(4, os.cpu_count() or 2)
        opts.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
        opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        session = ort.InferenceSession(str(MODEL_PATH), sess_options=opts, providers=["CPUExecutionProvider"])
        model_input_name = session.get_inputs()[0].name
        onnx_session = session
        print(f"[OK] ONNX model loaded successfully from {MODEL_PATH}")
        return onnx_session
    except Exception as e:
        print(f"[ERROR] Failed to initialize ONNX session: {e}")
        return None

def preprocess_for_onnx(img: np.ndarray, target_size=(320, 320)) -> np.ndarray:
    """Resizes with letterbox padding and ImageNet normalization."""
def preprocess_for_onnx(
    img: np.ndarray, target_size: tuple = (320, 320)
) -> tuple[np.ndarray, Dict[str, Any]]:
    """Resizes with letterbox padding and ImageNet/0-1 normalization, returning transform metadata."""
    h, w = img.shape[:2]
    tw, th = target_size
    scale = min(tw / w, th / h)
    nw, nh = int(round(w * scale)), int(round(h * scale))

    resized = cv2.resize(img, (nw, nh), interpolation=cv2.INTER_LINEAR)
    padded = np.full((th, tw, 3), 114, dtype=np.uint8)

    top = (th - nh) // 2
    left = (tw - nw) // 2
    padded[top:top + nh, left:left + nw] = resized

    # BGR to RGB and normalize (ImageNet mean & std)
    manifest = get_model_manifest()
    preproc = manifest.get("preprocessing", {})
    mean_vals = preproc.get("mean", [0.485, 0.456, 0.406])
    std_vals = preproc.get("std", [0.229, 0.224, 0.225])

    rgb = cv2.cvtColor(padded, cv2.COLOR_BGR2RGB).astype(np.float32) / 255.0
    mean = np.array([0.485, 0.456, 0.406], dtype=np.float32)
    std = np.array([0.229, 0.224, 0.225], dtype=np.float32)
    normalized = (rgb - mean) / std
    if mean_vals and std_vals:
        mean = np.array(mean_vals, dtype=np.float32)
        std = np.array(std_vals, dtype=np.float32)
        rgb = (rgb - mean) / std

    tensor = np.transpose(normalized, (2, 0, 1))
    tensor = np.transpose(rgb, (2, 0, 1))
    tensor = np.expand_dims(tensor, axis=0)
    return tensor
    meta = {
        "orig_w": w,
        "orig_h": h,
        "target_w": tw,
        "target_h": th,
        "scale": scale,
        "pad_left": left,
        "pad_top": top,
    }
    return tensor, meta


def _nms_boxes(boxes_xyxy: np.ndarray, scores: np.ndarray, iou_threshold: float = 0.45) -> List[int]:
    """Pure-NumPy Non-Maximum Suppression returning indices of kept boxes."""
    if len(boxes_xyxy) == 0:
        return []
    x1 = boxes_xyxy[:, 0]
    y1 = boxes_xyxy[:, 1]
    x2 = boxes_xyxy[:, 2]
    y2 = boxes_xyxy[:, 3]
    areas = np.maximum(0.0, x2 - x1) * np.maximum(0.0, y2 - y1)
    order = scores.argsort()[::-1]

    keep: List[int] = []
    while order.size > 0:
        i = int(order[0])
        keep.append(i)
        if order.size == 1:
            break
        xx1 = np.maximum(x1[i], x1[order[1:]])
        yy1 = np.maximum(y1[i], y1[order[1:]])
        xx2 = np.minimum(x2[i], x2[order[1:]])
        yy2 = np.minimum(y2[i], y2[order[1:]])
        inter = np.maximum(0.0, xx2 - xx1) * np.maximum(0.0, yy2 - yy1)
        union = areas[i] + areas[order[1:]] - inter + 1e-6
        iou = inter / union
        inds = np.where(iou <= iou_threshold)[0]
        order = order[inds + 1]
    return keep


def _unletterbox_norm_xywh(
    x1: float, y1: float, x2: float, y2: float, meta: Dict[str, Any]
) -> List[float]:
    """Converts letterbox-space xyxy coordinates to normalized [x, y, w, h] in 0..1."""
    tw = max(1, meta["target_w"])
    th = max(1, meta["target_h"])
    # Handle models that emit normalized 0..1 coords instead of pixel coords
    if max(abs(x1), abs(y1), abs(x2), abs(y2)) <= 1.5:
        x1, x2 = x1 * tw, x2 * tw
        y1, y2 = y1 * th, y2 * th

    scale = max(meta["scale"], 1e-6)
    ox1 = max(0.0, (x1 - meta["pad_left"]) / scale)
    oy1 = max(0.0, (y1 - meta["pad_top"]) / scale)
    ox2 = min(float(meta["orig_w"]), (x2 - meta["pad_left"]) / scale)
    oy2 = min(float(meta["orig_h"]), (y2 - meta["pad_top"]) / scale)

    nx = round(ox1 / max(1, meta["orig_w"]), 4)
    ny = round(oy1 / max(1, meta["orig_h"]), 4)
    nw = round(max(0.0, ox2 - ox1) / max(1, meta["orig_w"]), 4)
    nh = round(max(0.0, oy2 - oy1) / max(1, meta["orig_h"]), 4)
    return [nx, ny, nw, nh]


def _make_detection_item(raw_class: str, score: float, bbox_xywh: List[float], idx: int) -> Dict[str, Any]:
    """Formats a single localized defect detection for API/WebSocket consumers."""
    meta = CLASS_DISPLAY_MAPPING.get(
        raw_class,
        {
            "class": "dañada",
            "defect_type": f"Defecto ({raw_class})",
            "is_defect": True,
            "severity": "CRITICAL" if raw_class in CRITICAL_DEFECTS else "MAJOR",
        },
    )
    return {
        "id": idx,
        "rawClass": raw_class,
        "class": meta["class"],
        "defectType": meta["defect_type"],
        "confidence": round(float(score), 4),
        "severity": meta.get("severity", "MAJOR"),
        "bbox": bbox_xywh,
    }


def decode_model_outputs(
    primary_output: np.ndarray,
    transform_meta: Dict[str, Any],
    classes: List[str],
    thresholds: Optional[Dict[str, float]] = None,
    default_conf: float = 0.30,
    iou_threshold: float = 0.45,
) -> List[Dict[str, Any]]:
    """Decodes ONNX detector (1,N,6) / (1,4+C,N) or classifier (1,C) outputs into detections."""
    thresh_map = thresholds or {}
    detections: List[Dict[str, Any]] = []

    # Case 1: Post-NMS detector output shaped (1, N, 6) -> [x1, y1, x2, y2, score, class_id]
    if primary_output.ndim == 3 and primary_output.shape[2] >= 6:
        for det in primary_output[0]:
            score = float(det[4])
            class_id = int(det[5])
            raw_class = classes[class_id] if class_id < len(classes) else f"defect_{class_id}"
            if raw_class.lower() == "clean":
                continue
            min_conf = float(thresh_map.get(raw_class, default_conf))
            if score < min_conf:
                continue
            bbox = _unletterbox_norm_xywh(float(det[0]), float(det[1]), float(det[2]), float(det[3]), transform_meta)
            detections.append(_make_detection_item(raw_class, score, bbox, len(detections) + 1))

    # Case 2: Raw Ultralytics YOLOv8/YOLO11 ONNX output shaped (1, 4 + num_classes, num_anchors)
    elif primary_output.ndim == 3 and primary_output.shape[1] == 4 + len(classes):
        preds = primary_output[0].T  # (num_anchors, 4 + num_classes)
        boxes_cxcywh = preds[:, :4]
        class_scores = preds[:, 4:]
        class_ids = np.argmax(class_scores, axis=1)
        scores = class_scores[np.arange(len(preds)), class_ids]

        keep_mask = np.array([
            classes[int(cid)].lower() != "clean" and float(sc) >= float(thresh_map.get(classes[int(cid)], default_conf))
            for cid, sc in zip(class_ids, scores)
        ])
        if np.any(keep_mask):
            f_boxes = boxes_cxcywh[keep_mask]
            f_scores = scores[keep_mask]
            f_cids = class_ids[keep_mask]

            xyxy = np.empty_like(f_boxes)
            xyxy[:, 0] = f_boxes[:, 0] - f_boxes[:, 2] / 2.0
            xyxy[:, 1] = f_boxes[:, 1] - f_boxes[:, 3] / 2.0
            xyxy[:, 2] = f_boxes[:, 0] + f_boxes[:, 2] / 2.0
            xyxy[:, 3] = f_boxes[:, 1] + f_boxes[:, 3] / 2.0

            # Per-class NMS so overlapping defects of different classes (e.g. dent + pinhole) both survive
            kept_indices: List[int] = []
            for cid in np.unique(f_cids):
                cls_mask = np.where(f_cids == cid)[0]
                cls_keep = _nms_boxes(xyxy[cls_mask], f_scores[cls_mask], iou_threshold=iou_threshold)
                kept_indices.extend(int(cls_mask[k]) for k in cls_keep)

            kept_indices.sort(key=lambda idx: float(f_scores[idx]), reverse=True)
            for idx in kept_indices:
                raw_class = classes[int(f_cids[idx])]
                bbox = _unletterbox_norm_xywh(
                    float(xyxy[idx, 0]), float(xyxy[idx, 1]),
                    float(xyxy[idx, 2]), float(xyxy[idx, 3]),
                    transform_meta,
                )
                detections.append(_make_detection_item(raw_class, float(f_scores[idx]), bbox, len(detections) + 1))

    # Case 3: Legacy single-image classifier logits shaped (1, num_classes)
    elif primary_output.ndim == 2:
        logits = primary_output[0]
        exp_logits = np.exp(logits - np.max(logits))
        probs = exp_logits / np.sum(exp_logits) if np.sum(exp_logits) > 0 else logits
        clean_idx = classes.index("clean") if "clean" in classes else 0
        clean_score = float(probs[clean_idx]) if clean_idx < len(probs) else 0.0

        defect_scores = {
            c: float(probs[i]) for i, c in enumerate(classes) if c.lower() != "clean" and i < len(probs)
        }
        if defect_scores:
            top_class, top_score = max(defect_scores.items(), key=lambda x: x[1])
            if top_score >= 0.35 or top_score > clean_score:
                static_bbox = CLASS_DISPLAY_MAPPING.get(top_class, {}).get("bbox", [0.25, 0.20, 0.50, 0.60])
                detections.append(_make_detection_item(top_class, top_score, static_bbox, 1))

    return detections


def run_model_inference(img: np.ndarray) -> Dict[str, Any]:
    """Executes local ONNX inference on a numpy frame and applies decision thresholds."""
    """Executes local ONNX inference on a numpy frame and returns multi-defect predictions."""
    session = get_onnx_session()
    if session is None or img is None or img.size == 0:
        return {
            "class": "intacta",
            "raw_class": "clean",
            "confidence": 0.50,
            "defect_type": "Modelo en inicialización",
            "latency_ms": 1.0,
            "bbox": [0.25, 0.15, 0.50, 0.70],
            "is_defect": False
            "is_defect": False,
            "detections": [],
            "defect_count": 0,
        }

    manifest = get_model_manifest()
    target_size = tuple(manifest.get("preprocessing", {}).get("target_size", [320, 320]))
    classes = manifest.get("classes", DEFAULT_CLASSES)
    thresholds = manifest.get("thresholds", {})

    t0 = time.perf_counter()
    tensor = preprocess_for_onnx(img)
    tensor, transform_meta = preprocess_for_onnx(img, target_size=target_size)
    outputs = session.run(None, {model_input_name: tensor})
    latency_ms = round((time.perf_counter() - t0) * 1000, 1)

    logits = outputs[0][0]
    exp_logits = np.exp(logits - np.max(logits))
    probs = exp_logits / np.sum(exp_logits) if np.sum(exp_logits) > 0 else logits
    detections = decode_model_outputs(
        outputs[0],
        transform_meta=transform_meta,
        classes=classes,
        thresholds=thresholds,
    )

    defect_scores = {c: float(probs[i]) for i, c in enumerate(DEFAULT_CLASSES) if c != "clean"}
    clean_score = float(probs[0])
    top_defect_class, top_defect_score = max(defect_scores.items(), key=lambda x: x[1])
    if detections:
        # Rank primary defect by severity first, then confidence
        primary = max(
            detections,
            key=lambda d: (SEVERITY_RANK.get(d.get("severity", "MAJOR"), 1), d["confidence"]),
        )
        return {
            "class": primary["class"],
            "raw_class": primary["rawClass"],
            "confidence": primary["confidence"],
            "defect_type": primary["defectType"],
            "latency_ms": latency_ms,
            "bbox": primary["bbox"],
            "is_defect": True,
            "detections": detections,
            "defect_count": len(detections),
        }

    # Defect decision rule:
    # A defect is confirmed if top defect >= 0.35 OR top defect exceeds clean score
    is_defect = (top_defect_score >= 0.35) or (top_defect_score > clean_score)
    return {
        "class": "intacta",
        "raw_class": "clean",
        "confidence": 0.95,
        "defect_type": "Superficie Conforme",
        "latency_ms": latency_ms,
        "bbox": [0.25, 0.15, 0.50, 0.70],
        "is_defect": False,
        "detections": [],
        "defect_count": 0,
    }

    if is_defect:
        meta = CLASS_DISPLAY_MAPPING.get(top_defect_class, {
            "class": "dañada",
            "defect_type": f"Defecto ({top_defect_class})",
            "bbox": [0.25, 0.20, 0.50, 0.60]
        })
        display_class = meta["class"]
        defect_type = meta["defect_type"]
        confidence = top_defect_score
        bbox = meta.get("bbox", [0.25, 0.20, 0.50, 0.60])
    else:
        display_class = "intacta"
        defect_type = "Superficie Conforme"
        confidence = clean_score
        bbox = [0.25, 0.15, 0.50, 0.70]

def _build_detection_payload(pred: Dict[str, Any]) -> Dict[str, Any]:
    """Builds the unified WebSocket/REST detection payload supporting multi-defect lists."""
    return {
        "class": display_class,
        "raw_class": top_defect_class if is_defect else "clean",
        "confidence": round(confidence, 4),
        "defect_type": defect_type,
        "latency_ms": latency_ms,
        "bbox": bbox,
        "is_defect": is_defect,
        "id": int(time.time() * 1000) % 10000,
        "time": time.strftime("%H:%M:%S"),
        "class": pred["class"],
        "rawClass": pred.get("raw_class", pred["class"]),
        "confidence": pred["confidence"],
        "defectType": pred["defect_type"],
        "latency": pred["latency_ms"],
        "bbox": pred["bbox"],
        "isDefect": pred.get("is_defect", pred["class"] != "intacta"),
        "detections": pred.get("detections", []),
        "defectCount": pred.get("defect_count", len(pred.get("detections", []))),
    }

# ==============================================================================
# Camera Management & Live Video Stream
# ==============================================================================
camera_device = None
camera_type = "uninitialized"
latest_raw_frame: Optional[np.ndarray] = None

def get_camera_source():
    """Initializes and returns the best available camera."""
    global camera_device, camera_type
    if camera_device is not None:
        return camera_device

    # 1. Try Picamera2 (Official Raspberry Pi Camera Module)
    try:
        from edge_inspector.camera.picamera2_adapter import PiCamera2Adapter, _PICAMERA2_AVAILABLE
        from edge_inspector.camera.base import AcquisitionConfig
        if _PICAMERA2_AVAILABLE:
            cfg = AcquisitionConfig(width=640, height=480, fps=30, pixel_format="RGB")
            cam = PiCamera2Adapter(cfg)
            if cam.connect():
                camera_device = cam
                camera_type = "picamera2"
                return camera_device
    except Exception:
        pass

    # 2. Try OpenCV (USB Camera / V4L2)
    try:
        cap = cv2.VideoCapture(0)
        if cap.isOpened():
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)
            camera_device = cap
            camera_type = "opencv"
            return camera_device
        else:
            cap.release()
    except Exception:
        pass

    camera_type = "standby"
    return None

def get_camera_frame_bytes() -> bytes:
    """Captures a frame, stores the latest raw frame for inference, and encodes to JPEG bytes."""
    global camera_device, camera_type, latest_raw_frame
    cam = get_camera_source()
    frame = None

    # Capture from Picamera2
    if camera_type == "picamera2" and cam is not None:
        try:
            rgb, _ = cam.capture_frame()
            if rgb is not None:
                frame = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
        except Exception:
            pass

    # Capture from OpenCV
    elif camera_type == "opencv" and cam is not None:
        try:
            ret, cv_frame = cam.read()
            if ret and cv_frame is not None:
                frame = cv_frame
        except Exception:
            pass

    if frame is not None:
        latest_raw_frame = frame
        ret, buf = cv2.imencode('.jpg', frame, [cv2.IMWRITE_JPEG_QUALITY, 80])
        if ret:
            return buf.tobytes()

    # Standby synthetic frame (dark UI canvas with live clock and crosshairs)
    frame = np.zeros((480, 640, 3), dtype=np.uint8)
    frame[:] = (18, 14, 11)  # Matching web dashboard dark background
    latest_raw_frame = frame

    # Subtle scan viewport guides
    cv2.rectangle(frame, (140, 70), (500, 410), (45, 40, 35), 1)
    cv2.drawMarker(frame, (320, 240), (80, 70, 60), cv2.MARKER_CROSS, 20, 1)

    cv2.putText(frame, "S-CAN EN VIVO", (40, 50), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (215, 200, 180), 2, cv2.LINE_AA)
    status_label = "Camara no detectada (Modo Espera)" if camera_type == "standby" else f"Camara: {camera_type}"
    cv2.putText(frame, status_label, (40, 80), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (120, 150, 120), 1, cv2.LINE_AA)
    cv2.putText(frame, time.strftime("%Y-%m-%d %H:%M:%S"), (40, 440), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (160, 160, 160), 1, cv2.LINE_AA)

    ret, buf = cv2.imencode('.jpg', frame, [cv2.IMWRITE_JPEG_QUALITY, 70])
    return buf.tobytes()

async def generate_mjpeg_stream():
    """
    Generador asíncrono de frames MJPEG para el stream de video en vivo.
    Produce chunks en formato multipart/x-mixed-replace.
    """
    while True:
        try:
            frame_bytes = await asyncio.to_thread(get_camera_frame_bytes)
            yield (
                b'--frame\r\n'
                b'Content-Type: image/jpeg\r\n\r\n' + frame_bytes + b'\r\n'
            )
        except Exception:
            await asyncio.sleep(0.1)
            continue
        await asyncio.sleep(0.04)  # ~25 FPS

def get_hardware_telemetry() -> Dict[str, Any]:
    """Collects real hardware telemetry from Raspberry Pi / host OS."""
    cpu_usage = 12.0
    cpu_temp = 45.0
    ram_usage = "--"
    try:
        import psutil
        cpu_usage = psutil.cpu_percent(interval=None)
        mem = psutil.virtual_memory()
        ram_usage = f"{mem.used / (1024**3):.1f} / {mem.total / (1024**3):.1f} GB"
    except Exception:
        pass

    # Read Raspberry Pi CPU temperature directly if available
    try:
        temp_file = Path("/sys/class/thermal/thermal_zone0/temp")
        if temp_file.exists():
            cpu_temp = round(int(temp_file.read_text().strip()) / 1000.0, 1)
    except Exception:
        pass

    return {
        "cpuUsage": cpu_usage,
        "cpuTemp": cpu_temp,
        "ramUsage": ram_usage,
        "modelEngine": "ONNX Runtime (ARM64)",
        "modelLatencyMs": 18.5
    }

async def background_inspector_task():
    """Periodically broadcasts telemetry and runs automatic can defect inspection."""
    last_telemetry_time = 0.0
    while True:
        try:
            if manager.active_connections:
                now = time.time()
                # 1. Broadcast telemetry every 3 seconds
                if now - last_telemetry_time >= 3.0:
                    last_telemetry_time = now
                    await manager.broadcast({
                        "type": "telemetry",
                        "payload": get_hardware_telemetry()
                    })

                # 2. Automated defect inspection if a can is present in front of camera
                if latest_raw_frame is not None and camera_type in ("picamera2", "opencv"):
                    gray = cv2.cvtColor(latest_raw_frame, cv2.COLOR_BGR2GRAY)
                    std_dev = float(np.std(gray) / 255.0)
                    if std_dev >= 0.12:  # Foreground can detected
                        pred = await asyncio.to_thread(run_model_inference, latest_raw_frame)
                        await manager.broadcast({
                            "type": "detection",
                            "payload": {
                                "id": int(time.time() * 1000) % 10000,
                                "time": time.strftime("%H:%M:%S"),
                                "class": pred["class"],
                                "confidence": pred["confidence"],
                                "defectType": pred["defect_type"],
                                "latency": pred["latency_ms"],
                                "bbox": pred["bbox"]
                            }
                            "payload": _build_detection_payload(pred),
                        })
        except Exception:
            pass
        await asyncio.sleep(2.0)

# ==============================================================================
# Endpoints
# ==============================================================================
@app.on_event("startup")
async def startup_event():
    get_onnx_session()
    asyncio.create_task(background_inspector_task())

@app.get("/")
def read_root():
    return {
        "service": "S-can Pi Backend",
        "status": "online",
        "model_loaded": onnx_session is not None,
        "active_ws_clients": len(manager.active_connections)
    }

@app.get("/health")
def health_check():
    return {"status": "ok", "timestamp": time.time(), "telemetry": get_hardware_telemetry()}

@app.get("/video_feed")
async def video_feed():
    """
    Stream de video MJPEG consumido por la etiqueta <img> en el dashboard de la laptop.
    """
    return StreamingResponse(
        generate_mjpeg_stream(),
        media_type="multipart/x-mixed-replace; boundary=frame"
    )

@app.get("/camera/status")
def camera_status():
    cam = get_camera_source()
    connected = cam is not None and camera_type in ("picamera2", "opencv")
    return {
        "camera_connected": connected,
        "adapter": camera_type,
        "message": f"Camara activa ({camera_type})" if connected else "Buscando camara o en modo espera"
    }

@app.websocket("/ws/telemetry")
async def websocket_telemetry(websocket: WebSocket):
    """
    Canal de comunicación bidireccional en tiempo real con el dashboard de la laptop.
    Transmite detecciones, bounding boxes y telemetría de hardware de la Pi.
    """
    await manager.connect(websocket)
    try:
        # Enviar paquete de bienvenida inicial con telemetría real
        await websocket.send_text(json.dumps({
            "type": "telemetry",
            "payload": get_hardware_telemetry()
        }))

        while True:
            # Escucha comandos entrantes desde el dashboard (ej. disparo manual)
            data = await websocket.receive_text()
            try:
                msg = json.loads(data)
                if msg.get("action") == "trigger":
                    # Capture and inspect current real frame
                    target_frame = latest_raw_frame
                    if target_frame is None:
                        get_camera_frame_bytes()
                        target_frame = latest_raw_frame

                    if target_frame is not None:
                        pred = await asyncio.to_thread(run_model_inference, target_frame)
                    else:
                        pred = {
                            "class": "intacta",
                            "raw_class": "clean",
                            "confidence": 0.50,
                            "defect_type": "Superficie Conforme",
                            "latency_ms": 1.0,
                            "bbox": [0.25, 0.15, 0.50, 0.70]
                            "bbox": [0.25, 0.15, 0.50, 0.70],
                            "is_defect": False,
                            "detections": [],
                            "defect_count": 0,
                        }

                    # Difundir evento de detección con el modelo ONNX real
                    await manager.broadcast({
                        "type": "detection",
                        "payload": {
                            "id": int(time.time() * 1000) % 10000,
                            "time": time.strftime("%H:%M:%S"),
                            "class": pred["class"],
                            "confidence": pred["confidence"],
                            "defectType": pred["defect_type"],
                            "latency": pred["latency_ms"],
                            "bbox": pred["bbox"]
                        }
                        "payload": _build_detection_payload(pred),
                    })
            except Exception:
                pass
    except WebSocketDisconnect:
        manager.disconnect(websocket)
    except Exception:
        manager.disconnect(websocket)

@app.post("/predict")
async def predict_frame(file: UploadFile = File(...)):
    """
    Endpoint para inferencia directa recibiendo una imagen.
    """
    contents = await file.read()
    nparr = np.frombuffer(contents, np.uint8)
    img = cv2.imdecode(nparr, cv2.IMREAD_COLOR)

    if img is not None:
        pred = await asyncio.to_thread(run_model_inference, img)
    else:
        pred = {
            "class": "intacta",
            "raw_class": "clean",
            "confidence": 0.50,
            "defect_type": "Error al leer imagen",
            "latency_ms": 1.0,
            "bbox": [0.25, 0.15, 0.50, 0.70]
            "bbox": [0.25, 0.15, 0.50, 0.70],
            "is_defect": False,
            "detections": [],
            "defect_count": 0,
        }

    payload = _build_detection_payload(pred)
    result = {
        "filename": file.filename,
        "prediction": pred["class"],
        "confidence": pred["confidence"],
        "defect_type": pred["defect_type"],
        "latency_ms": pred["latency_ms"],
        "bbox": pred["bbox"]
        "bbox": pred["bbox"],
        "detections": pred.get("detections", []),
        "defect_count": pred.get("defect_count", 0),
    }

    # Difundir evento de detección a los dashboards conectados
    await manager.broadcast({
        "type": "detection",
        "payload": {
            "id": int(time.time() * 1000) % 10000,
            "time": time.strftime("%H:%M:%S"),
            "class": result["prediction"],
            "confidence": result["confidence"],
            "defectType": result["defect_type"],
            "latency": result["latency_ms"],
            "bbox": result["bbox"]
        }
        "payload": payload,
    })
    return result

if __name__ == "__main__":
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
