"""Built-in accelerator names, product spellings and optional engine metadata.

Only exact model names and documented packaging suffixes are folded. In particular,
a Ti, SUPER, laptop, workstation or later generation must not inherit a desktop
card's baseline just because its label starts with the same characters.
"""

import re

TAGS: dict[str, frozenset[str]] = {}
PRODUCTS: dict[str, str] = {}


def product_key(value: str) -> str:
    return re.sub(r"[\s_-]+", "-", value.strip().upper())


def _add(card: str, tags: str, *labels: str) -> None:
    TAGS[card] = frozenset(tags.split())
    for label in (card, *labels):
        key = product_key(label)
        if PRODUCTS.setdefault(key, card) != card:
            raise ValueError(f"ambiguous built-in product {label}")


# Compute and inference cards. Preserve the short names of existing baselines.
for _arch, _models in {
    "ampere": "A100 A800 A2 A10 A10G A16 A30 A40 A100X A30X",
    "hopper": "H100 H800 H200 H20 H100-NVL H200-NVL GH200",
    "blackwell": "B200 B300 GB200 GB300 B100 GB10",
    "ada": "L4 L20 L40 L40S L2",
    "turing": "T4 T4G",
    "volta": "V100 V100S V100D",
    "pascal": "P4 P40 P100",
    "maxwell": "M4 M6 M10 M40 M60",
    "kepler": "K10 K20 K20X K40 K80",
}.items():
    for _card in _models.split():
        _add(_card, f"nvidia {_arch}", f"Tesla-{_card}")

# Space, hyphen and underscore variants all use the same token boundaries.
for _arch, _series, _models in (
    ("blackwell", "RTX", "5050 5060 5060TI 5070 5070TI 5080 5090 5090D 5090D-V2"),
    ("ada", "RTX", "4050 4060 4060TI 4070 4070SUPER 4070TI 4070TISUPER 4080 4080SUPER "
                   "4090 4090D"),
    ("ampere", "RTX", "3050 3050TI 3060 3060TI 3070 3070TI 3080 3080TI 3090 3090TI"),
    ("turing", "RTX", "2050 2060 2060SUPER 2070 2070SUPER 2080 2080SUPER 2080TI"),
    ("turing", "GTX", "1630 1650 1650SUPER 1650TI 1660 1660SUPER 1660TI"),
    ("pascal", "GTX", "1050 1050TI 1060 1070 1070TI 1080 1080TI"),
    ("maxwell", "GTX", "750 750TI 950 960 970 980 980TI"),
):
    for _sku in _models.split():
        _card = _series + _sku
        _name = re.sub(r"(TI|SUPER|D)", r"-\1", _sku)
        _add(_card, f"nvidia {_arch}", f"{_series}-{_name}", f"{_series}-{_sku}",
             f"{_series}{_name}")

for _sku in (
    "2050 2060 2070 2070SUPER 2080 2080SUPER 3050 3050TI 3060 3070 3070TI 3080 3080TI "
    "4050 4060 4070 4080 4090 5050 5060 5070 5070TI 5080 5090"
).split():
    _name = re.sub(r"(TI|SUPER)", r"-\1", _sku)
    _add(f"RTX{_sku}-LAPTOP", " ".join(TAGS[f"RTX{_sku}"]),
         f"RTX-{_name}-Laptop-GPU", f"RTX-{_name}-Laptop")

for _card, _arch in (("TITAN-RTX", "turing"), ("TITAN-V", "volta"), ("TITAN-XP", "pascal")):
    _add(_card, f"nvidia {_arch}")

# RTX 6000 Ada, Quadro RTX 6000, RTX A6000 and RTX PRO 6000 are different GPUs.
for _sku in "4000 5000 6000 8000".split():
    _add(f"QUADRO-RTX-{_sku}", "nvidia turing", f"RTX-{_sku}")
for _sku in "M2000 M4000 M5000 M6000".split():
    _add(f"QUADRO-{_sku}", "nvidia maxwell")
for _sku in "P400 P600 P620 P1000 P2000 P2200 P4000 P5000 P6000 GP100".split():
    _add(f"QUADRO-{_sku}", "nvidia pascal")
for _sku in "T400 T600 T1000 T2000".split():
    _add(_sku, "nvidia turing", f"Quadro-{_sku}")
for _sku in "A400 A1000 A2000 A3000 A4000 A4500 A5000 A5500 A6000".split():
    _add(f"RTX-{_sku}", "nvidia ampere", f"RTX{_sku}")
for _sku in "1000 2000 2000E 3000 3500 4000 4000-SFF 4500 5000 5880 6000".split():
    _add(f"RTX-{_sku}-ADA", "nvidia ada", f"RTX-{_sku}-Ada-Generation")
for _sku in "2000 4000 4000-SFF 4500 5000 6000 6000-MAX-Q".split():
    _name = f"RTX-PRO-{_sku}-BLACKWELL"
    _add(_name, "nvidia blackwell", f"{_name}-Workstation-Edition")
_add("RTX-PRO-6000-BLACKWELL-SERVER", "nvidia blackwell",
     "RTX-PRO-6000-BLACKWELL-Server-Edition")

for _sku in "A500 A1000 A2000 A3000 A4000 A4500 A5000 A5500".split():
    _add(f"RTX-{_sku}-LAPTOP", "nvidia ampere", f"RTX-{_sku}-Laptop-GPU")
for _sku in "500 1000 2000 3000 3500 4000 5000".split():
    _add(f"RTX-{_sku}-ADA-LAPTOP", "nvidia ada", f"RTX-{_sku}-Ada-Generation-Laptop-GPU")
    _add(f"RTX-PRO-{_sku}-BLACKWELL-LAPTOP", "nvidia blackwell",
         f"RTX-PRO-{_sku}-Blackwell-Generation-Laptop-GPU")

for _sku in (
    "310 310B 310B1 310B2 310B3 310B4 310P 310P1 310P3 "
    "910 910A 910B 910B1 910B2 910B2C 910B3 910B4-1 910C"
).split():
    _add(f"ASCEND-{_sku}", "npu ascend", _sku, f"Ascend{_sku}", f"Huawei-Ascend{_sku}",
         f"Huawei-Ascend-{_sku}")
# The catalog historically publishes 910B4-1 under this product name.
PRODUCTS["ASCEND-910B4"] = "ASCEND-910B4-1"

for _arch, _models in {
    "cdna": "MI100",
    "cdna2": "MI210 MI250 MI250X",
    "cdna3": "MI300A MI300X MI308X MI325X",
    "cdna4": "MI350X MI355X",
}.items():
    for _card in _models.split():
        _add(_card, f"amd {_arch}", f"Instinct-{_card}", f"AMD-Instinct-{_card}", f"AMD-{_card}")
for _arch, _models in {
    "rdna": "RX-5500-XT RX-5600-XT RX-5700 RX-5700-XT PRO-W5500 PRO-W5700",
    "rdna2": "RX-6400 RX-6500-XT RX-6600 RX-6600-XT RX-6650-XT RX-6700 RX-6700-XT "
             "RX-6750-XT RX-6800 RX-6800-XT RX-6900-XT RX-6950-XT PRO-W6400 PRO-W6600 PRO-W6800",
    "rdna3": "RX-7600 RX-7600-XT RX-7700-XT RX-7800-XT RX-7900-GRE RX-7900-XT "
             "RX-7900-XTX PRO-W7500 PRO-W7600 PRO-W7700 PRO-W7800 PRO-W7900",
    "rdna4": "RX-9060 RX-9060-XT RX-9070 RX-9070-XT AI-PRO-R9700",
}.items():
    for _sku in _models.split():
        _add(f"RADEON-{_sku}", f"amd {_arch}", f"AMD-Radeon-{_sku}")
for _sku in "GAUDI2 GAUDI3 ARC-A770 ARC-B580 MAX-1100 MAX-1550".split():
    _add(f"INTEL-{_sku}", "intel", _sku, f"Intel-Data-Center-GPU-{_sku}")
for _sku in "MLU270 MLU290 MLU370 MLU590".split():
    _add(_sku, "cambricon", f"Cambricon-{_sku}")
for _sku in "Z100 K100 K100-AI K100S K100S-AI".split():
    _add(f"HYGON-{_sku}", "hygon", f"Hygon-DCU-{_sku}")

# Only strip vendor prefixes for that vendor. Never scan arbitrary substrings
# for a known token (H20 vs H200, or a conflicting 'A100-H100' label).
_PACKAGING = re.compile(
    r"(?:-(?:SXM\d*|PCIE|\d+-?(?:GB|G)|HBM[23]E?|GDDR6X?|AC|HGM|PG\d+|OEM))+$"
)


def builtin_card(key: str) -> str:
    if card := PRODUCTS.get(key):
        return card
    name = key.removeprefix("NVIDIA-").removeprefix("GEFORCE-")
    name = _PACKAGING.sub("", name)
    card = PRODUCTS.get(name)
    if card and "nvidia" in TAGS[card]:
        return card
    return ""
