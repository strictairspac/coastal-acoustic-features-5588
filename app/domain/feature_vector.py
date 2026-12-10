from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from functools import lru_cache
from math import isfinite, log10


def finite(value, label, low, high):
    if type(value) not in (int, float) or not isfinite(value) or not low <= value <= high:
        raise ValueError(f"{label}无有效测量")
    return float(value)


@lru_cache(maxsize=4096)
def _decimal_fraction(value):
    # Judge coverage by the decimal a person actually wrote down. Float division
    # makes 2.4 / 3 s evaluate to 0.7999999999999999, which would wrongly send a
    # segment that is exactly 80% usable back for remeasurement.
    try:
        return Fraction(Decimal(str(value)))
    except (InvalidOperation, ValueError, TypeError):
        raise ValueError("有效声段覆盖不足")


@lru_cache(maxsize=4096)
def _coverage_ratio(covered, duration):
    covered_exact = _decimal_fraction(covered)
    duration_exact = _decimal_fraction(duration)
    if duration_exact <= 0:
        raise ValueError("频率加权或覆盖不一致")
    if covered_exact > duration_exact:
        raise ValueError("频率加权或覆盖不一致")
    return covered_exact / duration_exact


@lru_cache(maxsize=64)
def _threshold(minimum):
    return _decimal_fraction(minimum)


@dataclass(frozen=True)
class Acoustic:
    rms_pa: float
    coverage: float
    coverage_ratio: Fraction
    band: tuple[int, int]
    weighting: str
    age_days: int
    feature_source: str

    @classmethod
    def decode(cls, record, policy):
        features = record["features"]
        version = features["schema"]
        if type(version) is not int:
            raise ValueError("特征版本不明")
        if version == 1:
            if features.get("unit") != "uPa_rms":
                raise ValueError("旧版测量单位不支持")
            pressure = finite(features["rms"], "声压", 0.01, 1e9) / 1e6
            covered = finite(features["usable_seconds"], "有效时长", 0, 86400)
            duration = finite(features["seconds"], "原始时长", 1, 86400)
            band = (features["band_low_hz"], features["band_high_hz"])
            weighting = features.get("weighting")
        elif version == 2:
            if features.get("unit") != "Pa_rms":
                raise ValueError("新版测量单位不支持")
            pressure = finite(features["rms"], "声压", 1e-8, 1000)
            covered = finite(features["coverage"], "覆盖率", 0, 1)
            duration = 1
            band = tuple(features["band_hz"])
            weighting = features.get("weighting")
        else:
            raise ValueError("特征版本不兼容")
        if len(band) != 2 or any(type(x) is not int for x in band) or not 0 < band[0] < band[1]:
            raise ValueError("声学采样频带无效")
        if weighting != policy["required_weighting"]:
            raise ValueError("频率加权或覆盖不一致")
        ratio = _coverage_ratio(covered, duration)
        calibrated = features.get("calibrated_days_ago")
        if type(calibrated) is not int or not 0 <= calibrated <= policy["calibration_max_age"]:
            raise ValueError("校准记录过期或缺失")
        return cls(pressure, float(ratio), ratio, band, weighting, calibrated, f"schema-{version}")

    def meets(self, minimum):
        return self.coverage_ratio >= _threshold(minimum)

    def level_db(self):
        return 20 * log10(self.rms_pa / 1e-6)
