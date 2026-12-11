from abc import ABC, abstractmethod
from collections import deque
import importlib.util
import io
import json
import os
from pathlib import Path
import pickle
import threading
import warnings

import numpy as np
from PIL import Image


ARENA_BOX = (0.0292, 0.1146, 0.9398, 0.6911)
ELIXIR_BAR_BOX = (0.0498, 0.9630, 0.9294, 0.0297)
CARD_SLOTS = (
    (0.2049, 0.8536, 0.1794, 0.1094),
    (0.3993, 0.8536, 0.1794, 0.1094),
    (0.5938, 0.8536, 0.1794, 0.1094),
    (0.7882, 0.8536, 0.1794, 0.1094),
)

TAM_ARENA = (320, 256)
TAM_ELIXIR = (32, 256)
TAM_CARTA = (128, 128)
TRAIN_REF_AREA = 540.0 * 960.0
EMPTY_CARD_LABEL = "<vacío>"
CARD_TYPES = ("Troop", "Spell", "Building")
DEFAULT_CATALOG_PATH = Path(__file__).resolve().parent / "data" / "cards_catalog.json"


class BasePredictor(ABC):
    @property
    @abstractmethod
    def model_version(self) -> str:
        raise NotImplementedError

    @abstractmethod
    def load(self) -> None:
        raise NotImplementedError

    @abstractmethod
    def is_ready(self) -> bool:
        raise NotImplementedError

    @abstractmethod
    def predict(self, frames: list[bytes], timestamp_ms: int | None) -> str:
        raise NotImplementedError


class PlaceholderPredictor(BasePredictor):
    """Fallback predictor that validates the 4-frame input contract until a trained model is wired."""

    def __init__(
        self,
        model_dir: str | None = None,
        version: str | None = None,
        default_recommendation: str | None = None,
    ) -> None:
        self._model_dir = Path(model_dir or os.environ.get("SM_MODEL_DIR", "/opt/ml/model"))
        self._version = version or os.environ.get("MODEL_VERSION", "placeholder-v0")
        self._default_recommendation = default_recommendation or os.environ.get(
            "PLACEHOLDER_RECOMMENDATION", "wait"
        )
        self._ready = False
        self._artifact_count = 0

    @property
    def model_version(self) -> str:
        return self._version

    def load(self) -> None:
        if self._model_dir.exists() and self._model_dir.is_dir():
            self._artifact_count = sum(1 for item in self._model_dir.rglob("*") if item.is_file())
        else:
            self._artifact_count = 0
        self._ready = True

    def is_ready(self) -> bool:
        return self._ready

    def predict(self, frames: list[bytes], timestamp_ms: int | None) -> str:
        if len(frames) != 4 or any(len(frame) == 0 for frame in frames):
            raise ValueError("Expected exactly 4 non-empty image frames.")
        return self._default_recommendation


def _load_module(module_name: str, file_path: Path):
    spec = importlib.util.spec_from_file_location(module_name, file_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not load module spec from {file_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _crop_resized(img: Image.Image, box: tuple[float, float, float, float], hw: tuple[int, int]) -> np.ndarray:
    width, height = img.size
    x, y, w, h = box
    cropped = img.crop((x * width, y * height, (x + w) * width, (y + h) * height))
    resized = cropped.resize((hw[1], hw[0]))
    return np.asarray(resized, dtype=np.float32)


def _crop_rgb_uint8(img: Image.Image, box: tuple[float, float, float, float]) -> tuple[np.ndarray, float]:
    width, height = img.size
    x, y, w, h = box
    cropped = img.crop((x * width, y * height, (x + w) * width, (y + h) * height))
    sat = float(np.asarray(cropped.convert("HSV"), dtype=np.float32)[..., 1].mean())
    return np.asarray(cropped, dtype=np.uint8), sat


def _estimate_elixir(img: Image.Image, box: tuple[float, float, float, float]) -> float:
    width, height = img.size
    x, y, w, h = box
    cropped = img.crop((x * width, y * height, (x + w) * width, (y + h) * height))
    arr = np.asarray(cropped, dtype=np.int16)
    if arr.size == 0:
        return 5.0
    r, g, b = arr[..., 0], arr[..., 1], arr[..., 2]
    magenta = (r > 130) & (b > 130) & (g < 110)
    col_fill = magenta.mean(axis=0) > 0.25
    fill_ratio = float(col_fill.mean())
    return float(np.clip(round(fill_ratio * 10.0, 2), 0.0, 10.0))


def _elixir_regen_rate(battle_sec: float) -> float:
    if battle_sec < 120.0:
        return 1.0 / 2.8
    if battle_sec < 240.0:
        return 1.0 / 1.4
    return 1.0 / 0.7


class ClashV5Predictor(BasePredictor):
    """Production inference predictor for the Clash Royale v5 CNN+LSTM Keras model."""

    def __init__(
        self,
        model_dir: str | None = None,
        catalog_path: str | None = None,
    ) -> None:
        self._model_dir = Path(model_dir or os.environ.get("SM_MODEL_DIR", "/opt/ml/model"))
        self._catalog_path = Path(catalog_path or os.environ.get("CARDS_CATALOG_PATH", str(DEFAULT_CATALOG_PATH)))
        self._lock = threading.Lock()
        self._ready = False
        self._version = "v5"

        self._umbral_jugar = 0.6219712495803833
        self._margen_elixir_s = 1.0
        self._error_barra = 0.3
        self._k_patrones = 4
        self._k_historia = 3
        self._d_historia = 15

        self._cartas: list[str] = []
        self._carta2id: dict[str, int] = {}
        self._zonas: list[str] = []
        self._zona2id: dict[str, int] = {}
        self._zona_rival = np.array([], dtype=bool)
        self._tropas_campo_rival: set[str] = set()
        self._name_es_by_key: dict[str, str] = {}
        self._cost_by_name_es: dict[str, float] = {}
        self._type_by_name_es: dict[str, str] = {}

        self._cnn_arena = None
        self._cnn_elixir = None
        self._cnn_cartas = None
        self._codificador = None
        self._kmeans_centers: np.ndarray | None = None
        self._model = None
        self._grilla_fn = None
        self._lector_cls = None
        self._clases_mano: list[str] = []
        self._lector_mano = None

        self._last_ts_ms: int | None = None
        self._match_start_ms: int | None = None
        self._play_history: deque[tuple[float, str, str]] = deque(maxlen=self._k_historia)

    @property
    def model_version(self) -> str:
        return self._version

    def is_ready(self) -> bool:
        return self._ready

    def _build_v5_model(self, keras, layers, ops, unidades: int, emb_dim: int, feat_dim: int, n_grilla: int):
        arena_in = keras.Input(shape=(4, feat_dim + n_grilla), name="arena")
        elixir_in = keras.Input(shape=(4, feat_dim), name="elixir")
        mano_in = keras.Input(shape=(4,), dtype="int32", name="mano")
        costo_in = keras.Input(shape=(4, 1), name="costo")
        alcanza_in = keras.Input(shape=(4,), name="alcanza")
        elixir_actual_in = keras.Input(shape=(1,), name="elixir_actual")
        carta_in = keras.Input(shape=(), dtype="int32", name="carta_elegida")
        legales_in = keras.Input(shape=(len(self._zonas),), name="zonas_legales")
        historia_in = keras.Input(shape=(self._k_historia, self._d_historia), name="historial")
        patron_in = keras.Input(shape=(self._k_patrones,), name="patron")

        resumen_historia = layers.LSTM(64, name="lstm_historial")(historia_in)
        _, estado_h, _ = layers.LSTM(unidades, return_state=True, name="lstm_temporal")(
            layers.Concatenate(name="arena_y_elixir")(
                [
                    arena_in[..., :feat_dim],
                    elixir_in,
                    layers.Dense(64, activation="relu", name="grilla_tropas")(arena_in[..., feat_dim:]),
                ]
            )
        )
        emb_carta = layers.Embedding(len(self._cartas), emb_dim, name="embedding_carta")
        mano_k = layers.Dense(unidades, name="proyeccion_mano")(
            layers.Concatenate()([emb_carta(mano_in), costo_in, ops.expand_dims(alcanza_in, -1)])
        )
        contexto = layers.Dense(unidades, activation="tanh", name="proyeccion")(
            layers.Concatenate()([estado_h, layers.Flatten()(mano_k), elixir_actual_in, resumen_historia, patron_in])
        )

        p_jugar = layers.Dense(1, activation="sigmoid", name="jugar")(contexto)

        pregunta = layers.Dense(unidades, name="pregunta_puntero")(contexto)
        puntajes = ops.einsum("bu,bku->bk", pregunta, mano_k) / np.sqrt(unidades)
        bloqueado = 1.0 - alcanza_in
        p_carta = layers.Activation("softmax", name="carta")(puntajes - 1e9 * bloqueado)

        z = layers.Concatenate()([contexto, emb_carta(carta_in)])
        logits_zona = layers.Dense(len(self._zonas), name="logits_zona")(z)
        p_zona = layers.Activation("softmax", name="zona")(logits_zona - 1e9 * (1.0 - legales_in))

        entradas = [
            arena_in,
            elixir_in,
            mano_in,
            costo_in,
            alcanza_in,
            elixir_actual_in,
            carta_in,
            legales_in,
            historia_in,
            patron_in,
        ]
        return keras.Model(entradas, {"jugar": p_jugar, "carta": p_carta, "zona": p_zona}, name="v2_estrategias")

    def load(self) -> None:
        import keras
        from keras import layers, ops

        manifest = json.loads((self._model_dir / "manifest.json").read_text(encoding="utf-8"))
        resumen = json.loads((self._model_dir / "modelo" / "resumen.json").read_text(encoding="utf-8"))
        self._clases_mano = json.loads((self._model_dir / "mano" / "clases.json").read_text(encoding="utf-8"))
        catalog_raw = json.loads(self._catalog_path.read_text(encoding="utf-8"))["cards"]

        self._version = str(manifest.get("version") or "v5")
        self._umbral_jugar = float(manifest.get("umbral_jugar", resumen.get("umbral_jugar", 0.62197)))
        self._margen_elixir_s = float(resumen.get("margen_elixir_s", 1.0))
        self._error_barra = float(resumen.get("error_barra", 0.3))
        self._k_patrones = int(resumen.get("k_patrones", 4))

        self._cartas = list(resumen["cartas"])
        self._carta2id = {name: idx for idx, name in enumerate(self._cartas)}
        self._zonas = list(resumen["zonas"])
        self._zona2id = {name: idx for idx, name in enumerate(self._zonas)}
        self._zona_rival = np.array(["rival" in zone for zone in self._zonas], dtype=bool)
        self._tropas_campo_rival = set(resumen.get("tropas_campo_rival", ["Minero", "Excavadora de duendes"]))
        self._d_historia = len(self._zonas) + len(CARD_TYPES) + 3

        self._name_es_by_key = {k: card["name_es"] for k, card in catalog_raw.items() if "name_es" in card}
        self._cost_by_name_es = {
            card["name_es"]: float(card["elixir"])
            for card in catalog_raw.values()
            if not card.get("is_evolution") and "name_es" in card and "elixir" in card
        }
        self._type_by_name_es = {
            card["name_es"]: str(card["type"])
            for card in catalog_raw.values()
            if not card.get("is_evolution") and "name_es" in card and "type" in card
        }

        mano_mod = _load_module("mano_seguimiento", self._model_dir / "codigo" / "mano_seguimiento.py")
        grilla_mod = _load_module("grilla_tropas", self._model_dir / "codigo" / "grilla_tropas.py")
        self._lector_cls = mano_mod.LectorMano
        self._grilla_fn = grilla_mod.grilla
        self._lector_mano = self._lector_cls(self._clases_mano)

        self._cnn_arena = keras.applications.MobileNetV3Small(
            input_shape=(*TAM_ARENA, 3), include_top=False, weights="imagenet", pooling="avg"
        )
        self._cnn_elixir = keras.applications.MobileNetV3Small(
            input_shape=(*TAM_ELIXIR, 3), include_top=False, weights="imagenet", pooling="avg"
        )
        self._cnn_cartas = keras.models.load_model(self._model_dir / "mano" / "cnn_cartas.keras", compile=False)
        self._codificador = keras.models.load_model(
            self._model_dir / "modelo" / "codificador_patrones.keras", compile=False
        )

        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            kmeans = pickle.loads((self._model_dir / "modelo" / "kmeans_patrones.pkl").read_bytes())
        self._kmeans_centers = np.asarray(kmeans.cluster_centers_, dtype=np.float32)

        feat_dim = int(self._cnn_arena.output_shape[-1])
        unidades = int(resumen.get("unidades", 256))
        emb_dim = int(resumen.get("emb_dim", 64))
        self._model = self._build_v5_model(
            keras, layers, ops, unidades=unidades, emb_dim=emb_dim, feat_dim=feat_dim, n_grilla=24
        )
        self._model.load_weights(self._model_dir / "modelo" / "pesos.weights.h5")

        # Warm up TensorFlow graphs so the first live request stays low-latency.
        self._warmup_graphs()
        self._ready = True

    def _warmup_graphs(self) -> None:
        dummy_a = np.zeros((1, *TAM_ARENA, 3), dtype=np.float32)
        dummy_e = np.zeros((1, *TAM_ELIXIR, 3), dtype=np.float32)
        dummy_c = np.zeros((4, *TAM_CARTA, 3), dtype=np.float32)
        dummy_h = np.zeros((1, self._k_historia, self._d_historia), dtype=np.float32)
        self._cnn_arena(dummy_a, training=False)
        self._cnn_elixir(dummy_e, training=False)
        self._cnn_cartas(dummy_c, training=False)
        latent = self._codificador(dummy_h, training=False)
        _ = latent.numpy()
        dummy_inputs = [
            np.zeros((1, 4, 600), dtype=np.float32),
            np.zeros((1, 4, 576), dtype=np.float32),
            np.zeros((1, 4), dtype=np.int32),
            np.zeros((1, 4, 1), dtype=np.float32),
            np.ones((1, 4), dtype=np.float32),
            np.zeros((1, 1), dtype=np.float32),
            np.zeros((1,), dtype=np.int32),
            np.ones((1, len(self._zonas)), dtype=np.float32),
            dummy_h,
            np.eye(self._k_patrones, dtype=np.float32)[:1],
        ]
        self._model(dummy_inputs, training=False)

    def _legal_zones(self, card_es: str) -> np.ndarray:
        if self._type_by_name_es.get(card_es) == "Spell" or card_es in self._tropas_campo_rival:
            return np.ones(len(self._zonas), dtype=np.float32)
        return (~self._zona_rival).astype(np.float32)

    def _affordable(self, card_es: str, elixir_val: float, battle_sec: float) -> bool:
        if card_es == EMPTY_CARD_LABEL or card_es not in self._cost_by_name_es:
            return False
        margin = _elixir_regen_rate(battle_sec) * self._margen_elixir_s + self._error_barra
        return self._cost_by_name_es[card_es] <= elixir_val + margin

    def _encode_history(self, now_sec: float) -> np.ndarray:
        hist = np.zeros((1, self._k_historia, self._d_historia), dtype=np.float32)
        recent = list(self._play_history)[::-1]
        for idx, (play_sec, card_es, zone) in enumerate(recent):
            if zone in self._zona2id:
                hist[0, idx, self._zona2id[zone]] = 1.0
            card_type = self._type_by_name_es.get(card_es)
            if card_type in CARD_TYPES:
                hist[0, idx, len(self._zonas) + CARD_TYPES.index(card_type)] = 1.0
            hist[0, idx, -3] = min(max(now_sec - play_sec, 0.0), 30.0) / 30.0
            hist[0, idx, -2] = self._cost_by_name_es.get(card_es, 0.0) / 10.0
            hist[0, idx, -1] = 1.0
        return hist

    def predict(self, frames: list[bytes], timestamp_ms: int | None) -> str:
        if len(frames) != 4 or any(len(frame) == 0 for frame in frames):
            raise ValueError("Expected exactly 4 non-empty image frames.")

        images = [Image.open(io.BytesIO(raw)).convert("RGB") for raw in frames]

        with self._lock:
            now_ms = int(timestamp_ms) if timestamp_ms is not None else int(
                (self._last_ts_ms + 1000) if self._last_ts_ms is not None else 0
            )
            if self._last_ts_ms is None or abs(now_ms - self._last_ts_ms) > 30_000:
                self._lector_mano = self._lector_cls(self._clases_mano)
                self._play_history.clear()
                self._match_start_ms = now_ms
            self._last_ts_ms = now_ms
            battle_sec = max(0.0, (now_ms - (self._match_start_ms or now_ms)) / 1000.0)

            arena_crops = np.stack([_crop_resized(img, ARENA_BOX, TAM_ARENA) for img in images])
            elixir_crops = np.stack([_crop_resized(img, ELIXIR_BAR_BOX, TAM_ELIXIR) for img in images])

            grillas = []
            for img in images:
                rgb_arr = np.asarray(img, dtype=np.uint8)
                h_px, w_px = rgb_arr.shape[:2]
                scale = TRAIN_REF_AREA / max(float(h_px * w_px), 1.0)
                grillas.append(self._grilla_fn(rgb_arr, ARENA_BOX) * scale)
            grilla_seq = np.stack(grillas).astype(np.float32)

            arena_feats = self._cnn_arena(arena_crops, training=False).numpy()
            elixir_feats = self._cnn_elixir(elixir_crops, training=False).numpy()
            arena_in = np.concatenate([arena_feats, grilla_seq], axis=-1)[None, ...].astype(np.float32)
            elixir_in = elixir_feats[None, ...].astype(np.float32)

            # Frame t-2s (index 2) is used to read the 4-card hand just like training.
            hand_img = images[2]
            slot_cnn_inputs = np.stack([_crop_resized(hand_img, box, TAM_CARTA) for box in CARD_SLOTS])
            slot_probs = self._cnn_cartas(slot_cnn_inputs, training=False).numpy()
            slot_crops, slot_sats = zip(*[_crop_rgb_uint8(hand_img, box) for box in CARD_SLOTS])
            hand_keys = self._lector_mano.leer(slot_probs, np.asarray(slot_sats, dtype=np.float32), list(slot_crops))
            hand_es = [EMPTY_CARD_LABEL if k == "empty" else self._name_es_by_key.get(k, EMPTY_CARD_LABEL) for k in hand_keys]

            elixir_now = _estimate_elixir(images[3], ELIXIR_BAR_BOX)
            mano_in = np.array([[self._carta2id.get(c, 0) for c in hand_es]], dtype=np.int32)
            costo_in = np.array([[[self._cost_by_name_es.get(c, 0.0) / 10.0] for c in hand_es]], dtype=np.float32)
            alcanza_vec = np.array(
                [[1.0 if self._affordable(c, elixir_now, battle_sec) else 0.0 for c in hand_es]], dtype=np.float32
            )
            elixir_actual_in = np.array([[elixir_now / 10.0]], dtype=np.float32)

            historia_in = self._encode_history(battle_sec)
            latent = self._codificador(historia_in, training=False).numpy()[0]
            pattern_idx = int(np.argmin(np.linalg.norm(self._kmeans_centers - latent[None, :], axis=1)))
            patron_in = np.eye(self._k_patrones, dtype=np.float32)[pattern_idx : pattern_idx + 1]

            if float(alcanza_vec.sum()) == 0.0:
                return "esperar"

            dummy_card = np.zeros((1,), dtype=np.int32)
            all_legal = np.ones((1, len(self._zonas)), dtype=np.float32)
            pass1 = self._model(
                [arena_in, elixir_in, mano_in, costo_in, alcanza_vec, elixir_actual_in, dummy_card, all_legal, historia_in, patron_in],
                training=False,
            )
            p_jugar = float(pass1["jugar"].numpy()[0, 0])
            if p_jugar < self._umbral_jugar:
                return "esperar"

            p_carta = pass1["carta"].numpy()[0]
            slot_idx = int(np.argmax(p_carta))
            chosen_card_id = int(mano_in[0, slot_idx])
            chosen_card_es = self._cartas[chosen_card_id]
            if chosen_card_es == EMPTY_CARD_LABEL:
                return "esperar"

            chosen_card_in = np.array([chosen_card_id], dtype=np.int32)
            legales_in = self._legal_zones(chosen_card_es)[None, :]
            pass2 = self._model(
                [arena_in, elixir_in, mano_in, costo_in, alcanza_vec, elixir_actual_in, chosen_card_in, legales_in, historia_in, patron_in],
                training=False,
            )
            zone_idx = int(np.argmax(pass2["zona"].numpy()[0]))
            chosen_zone = self._zonas[zone_idx]
            self._play_history.append((battle_sec, chosen_card_es, chosen_zone))
            return f"Juega {chosen_card_es} {chosen_zone}."


def create_predictor() -> BasePredictor:
    mode = os.environ.get("PREDICTOR_MODE", "auto").strip().lower()
    model_dir = Path(os.environ.get("SM_MODEL_DIR", "/opt/ml/model"))
    if mode != "placeholder" and (model_dir / "modelo" / "pesos.weights.h5").exists():
        return ClashV5Predictor(model_dir=str(model_dir))
    return PlaceholderPredictor(model_dir=str(model_dir))
