"""
face_embedding.py (Production Final)
---------------------------------------
Stage 1: Face Detection & Alignment (InsightFace Buffalo_L)
Stage 2: Face Restoration if needed (GFPGAN) — fixed 512x512 input
Stage 3: Identity Embedding Extraction (ArcFace 512D)

Output:
    numpy.ndarray (512,) float32 — L2-normalized identity embedding

Fixes applied vs previous version:
- GFPGAN upscale to 512x512 before has_aligned=True call
- Downscale restored face back to align_size after GFPGAN
- Removed dead size check in _is_low_quality (aligned crop is always align_size)
- Added fallback log when re-detection on restored crop returns nothing
"""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Optional, Tuple

import cv2
import numpy as np
from PIL import Image

logger = logging.getLogger(__name__)

# ─────────────────────────────────────────────────────────────
# Thresholds
# ─────────────────────────────────────────────────────────────
BLUR_THRESHOLD     = 100.0  # Laplacian variance — below this = blurry
MIN_DET_SCORE      = 0.65   # Reject weak detections
DEFAULT_ALIGN_SIZE = 112    # ArcFace canonical input size
GFPGAN_INPUT_SIZE  = 512    # GFPGAN expects 512x512 when has_aligned=True


# ─────────────────────────────────────────────────────────────
# Utilities
# ─────────────────────────────────────────────────────────────
def _to_rgb(image: Image.Image) -> Image.Image:
    if image.mode != "RGB":
        return image.convert("RGB")
    return image


def _rgb_to_bgr_np(image: Image.Image) -> np.ndarray:
    rgb = np.array(_to_rgb(image))
    return cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)


def _bbox_area(bbox: np.ndarray) -> float:
    """Correct area calculation for [x1, y1, x2, y2] bbox."""
    x1, y1, x2, y2 = map(float, bbox[:4])
    return max(0.0, x2 - x1) * max(0.0, y2 - y1)


def _blur_score(rgb_face: np.ndarray) -> float:
    """Laplacian variance — higher = sharper."""
    gray = cv2.cvtColor(rgb_face, cv2.COLOR_RGB2GRAY)
    return float(cv2.Laplacian(gray, cv2.CV_64F).var())


# ─────────────────────────────────────────────────────────────
# Face Embedding Extractor
# ─────────────────────────────────────────────────────────────
class FaceEmbeddingExtractor:

    def __init__(
        self,
        use_gpu: bool = True,
        align_size: int = DEFAULT_ALIGN_SIZE,
        gfpgan_model_path: str = "models/GFPGANv1.4.pth",
        max_concurrent_gpu_jobs: Optional[int] = 1,
    ):
        self.use_gpu = use_gpu
        self.align_size = align_size
        self.gfpgan_model_path = gfpgan_model_path
        self.app = None
        self.gfpgan = None
        self._loaded = False

        self._semaphore = (
            threading.Semaphore(max_concurrent_gpu_jobs)
            if max_concurrent_gpu_jobs is not None
            else None
        )

    # ─────────────────────────────────────────────────────────
    # Load InsightFace
    # ─────────────────────────────────────────────────────────
    def load(self):
        if self._loaded:
            return

        from insightface.app import FaceAnalysis

        providers = (
            ["CUDAExecutionProvider", "CPUExecutionProvider"]
            if self.use_gpu
            else ["CPUExecutionProvider"]
        )

        self.app = FaceAnalysis(name="buffalo_l", providers=providers)
        self.app.prepare(ctx_id=0 if self.use_gpu else -1, det_size=(640, 640))

        self._loaded = True
        logger.info("✅ InsightFace loaded")

    # ─────────────────────────────────────────────────────────
    # Load GFPGAN (lazy)
    # ─────────────────────────────────────────────────────────
    def _load_gfpgan(self):
        if self.gfpgan is not None:
            return

        model_path = Path(self.gfpgan_model_path)
        if not model_path.exists():
            logger.warning("⚠️  GFPGAN model not found — skipping restoration.")
            self.gfpgan = "unavailable"
            return

        from gfpgan import GFPGANer

        self.gfpgan = GFPGANer(
            model_path=str(model_path),
            upscale=1,
            arch="clean",
            channel_multiplier=2,
        )
        logger.info("✅ GFPGAN loaded")

    # ─────────────────────────────────────────────────────────
    # Quality Check — blur only
    # Size check removed: aligned crop is always exactly align_size x align_size
    # ─────────────────────────────────────────────────────────
    def _is_low_quality(self, aligned_rgb: np.ndarray) -> Tuple[bool, float]:
        blur = _blur_score(aligned_rgb)
        return blur < BLUR_THRESHOLD, blur

    # ─────────────────────────────────────────────────────────
    # Align Face
    # ─────────────────────────────────────────────────────────
    def _align_face(self, img_bgr: np.ndarray, face) -> np.ndarray:
        if face.kps is None:
            raise ValueError(
                "❌ Facial landmarks missing. "
                "Please upload a photo where your full face is clearly visible."
            )

        from insightface.utils.face_align import norm_crop

        return norm_crop(img_bgr, landmark=face.kps, image_size=self.align_size)

    # ─────────────────────────────────────────────────────────
    # GFPGAN Restoration
    # FIX: upscale 112 -> 512 before GFPGAN (has_aligned=True requires 512x512)
    #      then downscale restored face back to align_size for ArcFace
    # ─────────────────────────────────────────────────────────
    def _restore_face(self, aligned_bgr: np.ndarray) -> np.ndarray:
        """
        Input:  aligned_bgr — shape (align_size, align_size, 3) BGR
        Output: restored_bgr — shape (align_size, align_size, 3) BGR
        """
        # Step 1: Upscale to 512x512 — required by GFPGAN when has_aligned=True
        upscaled = cv2.resize(
            aligned_bgr,
            (GFPGAN_INPUT_SIZE, GFPGAN_INPUT_SIZE),
            interpolation=cv2.INTER_CUBIC,
        )

        # Step 2: Restore with GFPGAN (now correctly receiving 512x512)
        _, _, restored_512 = self.gfpgan.enhance(
            upscaled,
            has_aligned=True,       # correct — 512x512 aligned face
            only_center_face=True,
            paste_back=False,
        )

        # Step 3: Downscale back to align_size for ArcFace
        restored = cv2.resize(
            restored_512,
            (self.align_size, self.align_size),
            interpolation=cv2.INTER_AREA,
        )

        return restored

    # ─────────────────────────────────────────────────────────
    # Main Extraction
    # ─────────────────────────────────────────────────────────
    def extract(self, image: Image.Image) -> np.ndarray:
        """
        Full pipeline:
            PIL Image
              -> detect faces -> pick largest by true area
              -> align (112x112)
              -> blur quality check
              -> GFPGAN if blurry (112 -> 512 -> restore -> 112)
              -> re-detect on restored crop for best embedding stability
              -> ArcFace 512D embedding -> L2 normalize

        Returns:
            np.ndarray (512,) float32, L2-normalized

        Raises:
            ValueError: no face detected, low confidence, or bad landmarks
        """
        if not self._loaded:
            self.load()

        image = _to_rgb(image)
        img_bgr = _rgb_to_bgr_np(image)

        if self._semaphore:
            self._semaphore.acquire()

        try:
            # ── Stage 1: Detect ──────────────────────────────
            faces = self.app.get(img_bgr)
            if not faces:
                raise ValueError(
                    "❌ No face detected. Please upload a clear, well-lit photo."
                )

            # Pick largest face by correct [x1,y1,x2,y2] area
            face = max(faces, key=lambda f: _bbox_area(f.bbox))

            if float(face.det_score) < MIN_DET_SCORE:
                raise ValueError(
                    f"❌ Face detection confidence too low ({face.det_score:.2f}). "
                    "Please upload a clearer photo."
                )

            # ── Stage 1b: Align ──────────────────────────────
            aligned_bgr = self._align_face(img_bgr, face)
            aligned_rgb = cv2.cvtColor(aligned_bgr, cv2.COLOR_BGR2RGB)

            # ── Stage 2: Quality gate + GFPGAN ───────────────
            low_q, blur = self._is_low_quality(aligned_rgb)

            if low_q:
                logger.info(f"🔧 Low quality detected (blur={blur:.1f}) — restoring ...")
                self._load_gfpgan()

                if self.gfpgan != "unavailable":
                    aligned_bgr = self._restore_face(aligned_bgr)

                    # Re-detect on restored crop for cleaner embedding.
                    # May return empty if face fills the entire 112x112 frame.
                    restored_faces = self.app.get(aligned_bgr)
                    if restored_faces:
                        face = max(
                            restored_faces,
                            key=lambda f: float(getattr(f, "det_score", 0.0)),
                        )
                        logger.info("✅ Re-detection on restored crop succeeded")
                    else:
                        logger.info(
                            "ℹ️  Re-detection on restored crop returned nothing "
                            "— using original face embedding"
                        )

            # ── Stage 3: ArcFace Embedding ───────────────────
            embedding = np.asarray(face.embedding, dtype=np.float32)

            norm = float(np.linalg.norm(embedding))
            if norm < 1e-12:
                raise ValueError(
                    "❌ Invalid embedding (norm too small) — bad face crop or model issue."
                )

            embedding = embedding / norm

            logger.info(
                f"✅ Embedding extracted | "
                f"det_score={float(face.det_score):.3f} | "
                f"blur={blur:.1f} | "
                f"shape={embedding.shape}"
            )

            return embedding  # (512,) float32

        finally:
            if self._semaphore:
                self._semaphore.release()

    # ─────────────────────────────────────────────────────────
    # Save / Load
    # ─────────────────────────────────────────────────────────
    def save_embedding(self, embedding: np.ndarray, path: str):
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        np.save(str(p), embedding.astype(np.float32))
        logger.info(f"💾 Embedding saved -> {p}")

    def load_embedding(self, path: str) -> np.ndarray:
        return np.load(path).astype(np.float32)


# ─────────────────────────────────────────────────────────────
# Singleton — one instance per server process
# ─────────────────────────────────────────────────────────────
face_extractor = FaceEmbeddingExtractor(
    use_gpu=True,
    align_size=112,                  # ArcFace canonical size
    gfpgan_model_path="models/GFPGANv1.4.pth",
    max_concurrent_gpu_jobs=1,       # bump to 2 on A100 if VRAM allows
)