"""Server-side face embedding, matching and multi-sample registration service."""

import json
import os
import threading
import time

import cv2
import numpy as np
from insightface.app import FaceAnalysis

MAX_SAMPLES = 12          # 每人最多保留的人脸特征数
REGISTER_DET_THRESH = 0.55  # 注册时放宽检测阈值，避免"拍了却识别不到脸"


class FaceRecognitionService:
    """Load the registered face database, match uploaded frames, and register new faces."""

    def __init__(self, db_path, similarity_threshold=0.35, det_thresh=0.2):
        self.db_path = db_path
        self.similarity_threshold = float(similarity_threshold)
        self._lock = threading.Lock()
        self.face_database = self._load()
        if not isinstance(self.face_database, dict):
            raise ValueError("人脸库格式无效")

        self.model = FaceAnalysis(
            name="buffalo_l",
            providers=["CPUExecutionProvider"],
        )
        # NoIR 相机/偏色画面下检测分只有 0.2 左右，阈值太高会把真人脸直接丢掉
        self.model.prepare(ctx_id=-1, det_size=(640, 640), det_thresh=float(det_thresh))

    # ------------------------------------------------------------ 存储
    def _load(self):
        with open(self.db_path, "r", encoding="utf-8") as database_file:
            return json.load(database_file)

    def _save(self, data):
        tmp = self.db_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, self.db_path)

    # ------------------------------------------------------------ 人脸检测
    def _decode(self, image_bytes, upscale=True):
        image_array = np.frombuffer(image_bytes, dtype=np.uint8)
        image = cv2.imdecode(image_array, cv2.IMREAD_COLOR)
        if image is None:
            raise ValueError("图片无法读取")
        if upscale:
            h, w = image.shape[:2]
            short = min(h, w)
            if short < 480:                    # 小图放大，提升检出率
                scale = 480.0 / short
                image = cv2.resize(image, (int(w * scale), int(h * scale)),
                                   interpolation=cv2.INTER_CUBIC)
        return image

    def _get_faces(self, image, det_thresh=None):
        """在降低检测阈值的情况下取人脸（注册场景）。"""
        det_model = getattr(self.model, "det_model", None)
        old = getattr(det_model, "det_thresh", None)
        try:
            if det_thresh is not None and det_model is not None:
                det_model.det_thresh = det_thresh
            return self.model.get(image)
        finally:
            if det_thresh is not None and det_model is not None and old is not None:
                det_model.det_thresh = old

    def _extract_embedding(self, image_bytes):
        image = self._decode(image_bytes)
        faces = self._get_faces(image, REGISTER_DET_THRESH)
        if not faces:
            faces = self._get_faces(image)      # 再按默认阈值试一次
        if not faces:
            raise ValueError("没有检测到人脸")
        face = sorted(faces, key=lambda item: item.det_score, reverse=True)[0]
        embedding = np.asarray(face.embedding, dtype=np.float32)
        embedding /= np.linalg.norm(embedding) + 1e-7
        return embedding, float(face.det_score), image.shape[:2]

    # ------------------------------------------------------------ 识别
    def _record_samples(self, record):
        """取出特征样本；旧数据只有 features 时当作单样本。"""
        vectors = []
        samples = record.get("samples")
        if isinstance(samples, list):
            for item in samples:
                if isinstance(item, list) and len(item) == 512:
                    vectors.append(item)
        if not vectors:
            features = record.get("features")
            if isinstance(features, list) and len(features) == 512:
                vectors.append(features)
        return vectors

    def recognize_detail(self, image_bytes):
        """识别并返回诊断信息：检测到几张脸、最相近的登记人与其相似度。"""
        image = self._decode(image_bytes, upscale=False)
        faces = self.model.get(image)
        faces = sorted(faces, key=lambda item: item.det_score, reverse=True)

        result = {
            "faces": len(faces),
            "det_score": round(float(faces[0].det_score), 4) if faces else 0.0,
            "name": None,
            "best_name": None,
            "best_similarity": 0.0,
            "threshold": self.similarity_threshold,
        }
        if not faces:
            return result

        best_similarity = 0.0
        best_name = None
        for face in faces[:3]:
            embedding = np.asarray(face.embedding, dtype=np.float32)
            embedding /= np.linalg.norm(embedding) + 1e-7
            for record in self.face_database.values():
                if not isinstance(record, dict):
                    continue
                name = record.get("name")
                if not isinstance(name, str) or not name.strip():
                    continue
                for vector in self._record_samples(record):
                    database_embedding = np.asarray(vector, dtype=np.float32)
                    if database_embedding.shape != embedding.shape:
                        continue
                    database_embedding /= np.linalg.norm(database_embedding) + 1e-7
                    similarity = float(np.dot(embedding, database_embedding))
                    if similarity > best_similarity:
                        best_similarity = similarity
                        best_name = name

        result["best_similarity"] = round(best_similarity, 4)
        result["best_name"] = best_name
        if best_name is not None and best_similarity >= self.similarity_threshold:
            result["name"] = best_name
        return result

    def recognize(self, image_bytes):
        """兼容旧调用：只返回姓名或 None。"""
        return self.recognize_detail(image_bytes)["name"]

    # ------------------------------------------------------------ 注册（多样本）
    def register(self, name, images, max_samples=MAX_SAMPLES):
        """用一组照片注册/补充人脸特征，返回汇总信息。

        images: bytes 或 bytes 列表；多帧会分别提取特征一起保存。
        """
        name = (name or "").strip()
        if not name:
            raise ValueError("缺少姓名")
        if isinstance(images, (bytes, bytearray)):
            images = [bytes(images)]
        images = [item for item in images if item]

        embeddings, scores, rejected = [], [], 0
        for data in images:
            try:
                embedding, score, shape = self._extract_embedding(data)
            except ValueError:
                rejected += 1
                continue
            embeddings.append(embedding)
            scores.append(round(score, 4))

        if not embeddings:
            raise ValueError("这一组照片都没有检测到人脸，请正对镜头、光线充足后重试")

        mean = np.mean(np.stack(embeddings), axis=0)
        mean /= np.linalg.norm(mean) + 1e-7

        with self._lock:
            data = self._load()
            if not isinstance(data, dict):
                data = {}

            key = None
            for existing_key, record in data.items():
                if isinstance(record, dict) and record.get("name") == name:
                    key = existing_key
                    break

            samples = []
            if key is not None:
                samples = [list(map(float, v)) for v in self._record_samples(data[key])]

            for embedding in embeddings:
                samples.append([float(v) for v in embedding])
            samples = samples[-max_samples:]

            record = {
                "name": name,
                "features": [float(v) for v in mean],
                "samples": samples,
                "det_score": max(scores),
                "det_scores": scores,
                "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            }
            if key is None:
                key = str(int(time.time() * 1000))
            data[key] = record
            self._save(data)
            self.face_database = data

        return {
            "id": key,
            "name": name,
            "samples": len(samples),
            "accepted": len(embeddings),
            "rejected": rejected,
            "det_scores": scores,
        }

    def list_faces(self):
        with self._lock:
            data = self._load()
        rows = []
        for key, record in data.items():
            if not isinstance(record, dict):
                continue
            rows.append({
                "id": key,
                "name": record.get("name"),
                "created_at": record.get("created_at"),
                "samples": len(self._record_samples(record)),
            })
        rows.sort(key=lambda item: str(item.get("created_at") or ""), reverse=True)
        return rows

    def delete(self, face_id):
        with self._lock:
            data = self._load()
            if face_id not in data:
                return False
            del data[face_id]
            self._save(data)
            self.face_database = data
        return True
