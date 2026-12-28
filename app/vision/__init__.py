"""Aşama 1: Modüler, çoklu kameraya hazır ve GTX 1070 (CUDA 12.6) destekli görsel analiz paketi."""

from app.vision.bag_dataset import DEFAULT_BAG_DATASET_DIR, BagDatasetManager
from app.vision.bag_tracker import BagDetection, BagOwnershipTracker, HybridBagEngine, OIV7_BAG_MODEL
from app.vision.calibration import AutoCalibrator, CalibrationProposal, CameraShiftMonitor
from app.vision.camera_stream import CameraManager, RTSPCameraStream
from app.vision.config import (
    DEFAULT_STORAGE_DIR,
    CameraSpec,
    VisionConfigStore,
    machine_dpapi_seal,
    machine_dpapi_unseal,
)
from app.vision.encrypted_recorder import EncryptedClipRecorder
from app.vision.face_recognition import CustomerFaceVault, FaceRecognitionEngine, ensure_face_models
from app.vision.gpu_runtime import probe_gpu_runtime
from app.vision.people_tracker import (
    DEFAULT_MODELS_DIR,
    EntryLine,
    LineCrossingCounter,
    PersonTrackState,
    YoloByteTrackPeopleCounter,
)
from app.vision.receipt_matcher import ReceiptCheckAlert, ReceiptCheckEngine, SaleRecord
from app.vision.staff_reports import StaffPerformanceReporter
from app.vision.shelf_interaction import (
    HandObservation,
    ShelfInteractionAnalyzer,
    ShelfInteractionEngine,
    ShelfInteractionEvent,
    YoloPoseHandDetector,
)

__all__ = [
    "DEFAULT_STORAGE_DIR",
    "DEFAULT_MODELS_DIR",
    "CameraSpec",
    "VisionConfigStore",
    "machine_dpapi_seal",
    "machine_dpapi_unseal",
    "probe_gpu_runtime",
    "RTSPCameraStream",
    "CameraManager",
    "EncryptedClipRecorder",
    "EntryLine",
    "PersonTrackState",
    "LineCrossingCounter",
    "YoloByteTrackPeopleCounter",
    "CalibrationProposal",
    "AutoCalibrator",
    "CameraShiftMonitor",
    "HandObservation",
    "ShelfInteractionEvent",
    "ShelfInteractionAnalyzer",
    "YoloPoseHandDetector",
    "ShelfInteractionEngine",
    "BagDetection",
    "BagOwnershipTracker",
    "HybridBagEngine",
    "OIV7_BAG_MODEL",
    "DEFAULT_BAG_DATASET_DIR",
    "BagDatasetManager",
    "SaleRecord",
    "ReceiptCheckAlert",
    "ReceiptCheckEngine",
    "CustomerFaceVault",
    "FaceRecognitionEngine",
    "ensure_face_models",
    "StaffPerformanceReporter",
]
