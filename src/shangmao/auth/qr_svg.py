"""零外部依赖的 ISO/IEC 18004 标准二维码离线 SVG 生成器（V21-WO-06）。

支持 Byte 模式、纠错等级 M、版本 1～12（最长可编码 287 字节 UTF-8 URL），
纯内存生成紧凑 SVG `<path>`，绝不请求任何外部二维码接口，兼容微信/iOS/Android 原生扫码。
"""

from __future__ import annotations

from html import escape

# GF(256) 指数/对数查表（本原多项式 x^8 + x^4 + x^3 + x^2 + 1 = 0x11D）
_GF_EXP = [0] * 512
_GF_LOG = [0] * 256
_x = 1
for _i in range(255):
    _GF_EXP[_i] = _x
    _GF_LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _GF_EXP[_i] = _GF_EXP[_i - 255]

# ISO/IEC 18004 Table 9 (ECC Level M):
# version -> (ec_cw_per_block, g1_blocks, g1_data_cw, g2_blocks, g2_data_cw)
_VERSION_SPEC_M: dict[int, tuple[int, int, int, int, int]] = {
    1: (10, 1, 16, 0, 0),
    2: (16, 1, 28, 0, 0),
    3: (26, 1, 44, 0, 0),
    4: (18, 2, 32, 0, 0),
    5: (24, 2, 43, 0, 0),
    6: (16, 4, 27, 0, 0),
    7: (18, 4, 31, 0, 0),
    8: (22, 2, 38, 2, 39),
    9: (22, 3, 36, 2, 37),
    10: (26, 4, 43, 1, 44),
    11: (30, 1, 50, 4, 51),
    12: (22, 6, 36, 2, 37),
}

_ALIGNMENT_CENTERS: dict[int, tuple[int, ...]] = {
    1: (),
    2: (6, 18),
    3: (6, 22),
    4: (6, 26),
    5: (6, 30),
    6: (6, 34),
    7: (6, 22, 38),
    8: (6, 24, 42),
    9: (6, 26, 46),
    10: (6, 28, 50),
    11: (6, 30, 54),
    12: (6, 32, 58),
}


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _rs_generator(degree: int) -> list[int]:
    poly = [1]
    for i in range(degree):
        root = _GF_EXP[i]
        nxt = [0] * (len(poly) + 1)
        for j, coef in enumerate(poly):
            nxt[j] ^= coef
            nxt[j + 1] ^= _gf_mul(coef, root)
        poly = nxt
    return poly


def _rs_remainder(data: list[int], ec_len: int) -> list[int]:
    gen = _rs_generator(ec_len)
    rem = [*data, *([0] * ec_len)]
    for i in range(len(data)):
        factor = rem[i]
        if factor != 0:
            for j, coef in enumerate(gen):
                rem[i + j] ^= _gf_mul(coef, factor)
    return rem[len(data) :]


def _select_version(payload_len: int) -> int:
    for version in range(1, 13):
        _, g1_b, g1_d, g2_b, g2_d = _VERSION_SPEC_M[version]
        total_data_cw = g1_b * g1_d + g2_b * g2_d
        count_bits = 8 if version <= 9 else 16
        # 4-bit mode + count_bits + 8*payload_len <= total_data_cw * 8
        if 4 + count_bits + 8 * payload_len <= total_data_cw * 8:
            return version
    raise ValueError(f"二维码内容过长（{payload_len} 字节），超过离线二维码容量上限")


def _encode_codewords(payload: bytes, version: int) -> list[int]:
    ec_len, g1_b, g1_d, g2_b, g2_d = _VERSION_SPEC_M[version]
    total_data_cw = g1_b * g1_d + g2_b * g2_d
    count_bits = 8 if version <= 9 else 16

    bits: list[int] = []

    def _append_bits(val: int, width: int) -> None:
        for shift in range(width - 1, -1, -1):
            bits.append((val >> shift) & 1)

    _append_bits(0b0100, 4)  # Byte mode
    _append_bits(len(payload), count_bits)
    for byte in payload:
        _append_bits(byte, 8)

    cap_bits = total_data_cw * 8
    term_len = min(4, cap_bits - len(bits))
    _append_bits(0, term_len)
    while len(bits) % 8 != 0:
        bits.append(0)

    data_cw = [0] * (len(bits) // 8)
    for i in range(len(data_cw)):
        v = 0
        for b in bits[i * 8 : (i + 1) * 8]:
            v = (v << 1) | b
        data_cw[i] = v

    pad_bytes = (0xEC, 0x11)
    pad_idx = 0
    while len(data_cw) < total_data_cw:
        data_cw.append(pad_bytes[pad_idx & 1])
        pad_idx += 1

    # 分块并计算 Reed-Solomon 纠错码字
    blocks: list[list[int]] = []
    ec_blocks: list[list[int]] = []
    pos = 0
    for count, size in ((g1_b, g1_d), (g2_b, g2_d)):
        for _ in range(count):
            blk = data_cw[pos : pos + size]
            pos += size
            blocks.append(blk)
            ec_blocks.append(_rs_remainder(blk, ec_len))

    # 交织数据码字 + 纠错码字
    out: list[int] = []
    max_data = max(len(b) for b in blocks)
    for i in range(max_data):
        for blk in blocks:
            if i < len(blk):
                out.append(blk[i])
    for i in range(ec_len):
        for eblk in ec_blocks:
            out.append(eblk[i])
    return out


def _format_bits(mask: int) -> int:
    # ECC Level M = 0b00
    data = (0b00 << 3) | (mask & 0b111)
    rem = data << 10
    for shift in range(4, -1, -1):
        if rem & (1 << (shift + 10)):
            rem ^= 0x537 << shift
    return ((data << 10) | rem) ^ 0x5412


def _version_bits(version: int) -> int:
    rem = version << 12
    for shift in range(5, -1, -1):
        if rem & (1 << (shift + 12)):
            rem ^= 0x1F25 << shift
    return (version << 12) | rem


def _mask_bit(mask: int, r: int, c: int) -> bool:
    if mask == 0:
        return (r + c) % 2 == 0
    if mask == 1:
        return r % 2 == 0
    if mask == 2:
        return c % 3 == 0
    if mask == 3:
        return (r + c) % 3 == 0
    if mask == 4:
        return ((r // 2) + (c // 3)) % 2 == 0
    if mask == 5:
        return ((r * c) % 2 + (r * c) % 3) == 0
    if mask == 6:
        return (((r * c) % 2 + (r * c) % 3) % 2) == 0
    return (((r + c) % 2 + (r * c) % 3) % 2) == 0


def _build_function_grid(version: int) -> tuple[list[list[bool]], list[list[bool]]]:
    size = 17 + 4 * version
    modules = [[False] * size for _ in range(size)]
    is_func = [[False] * size for _ in range(size)]

    def _set_func(r: int, c: int, dark: bool) -> None:
        if 0 <= r < size and 0 <= c < size:
            modules[r][c] = dark
            is_func[r][c] = True

    def _place_finder(top: int, left: int) -> None:
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = top + dr, left + dc
                if 0 <= r < size and 0 <= c < size:
                    in_outer = 0 <= dr <= 6 and 0 <= dc <= 6
                    on_border = dr in (0, 6) or dc in (0, 6)
                    in_center = 2 <= dr <= 4 and 2 <= dc <= 4
                    _set_func(r, c, in_outer and (on_border or in_center))

    _place_finder(0, 0)
    _place_finder(0, size - 7)
    _place_finder(size - 7, 0)

    # 定时图形
    for i in range(8, size - 8):
        dark = i % 2 == 0
        _set_func(6, i, dark)
        _set_func(i, 6, dark)

    # 校准图形
    centers = _ALIGNMENT_CENTERS[version]
    for cr in centers:
        for cc in centers:
            if is_func[cr][cc]:
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    dark = max(abs(dr), abs(dc)) != 1
                    _set_func(cr + dr, cc + dc, dark)

    # 格式信息保留位 + 固定黑点
    for i in range(9):
        if not is_func[8][i]:
            _set_func(8, i, False)
        if not is_func[i][8]:
            _set_func(i, 8, False)
    for i in range(8):
        _set_func(8, size - 1 - i, False)
        _set_func(size - 1 - i, 8, False)
    _set_func(size - 8, 8, True)

    # 版本信息（V >= 7）
    if version >= 7:
        vbits = _version_bits(version)
        for i in range(18):
            bit = bool((vbits >> i) & 1)
            a = size - 11 + (i % 3)
            b = i // 3
            _set_func(a, b, bit)
            _set_func(b, a, bit)

    return modules, is_func


def _write_format_info(modules: list[list[bool]], mask: int) -> None:
    size = len(modules)
    fbits = _format_bits(mask)

    # 左上角（bit 0..14 按标准位置写入）
    for i in range(6):
        modules[8][i] = bool((fbits >> (14 - i)) & 1)
    modules[8][7] = bool((fbits >> 8) & 1)
    modules[8][8] = bool((fbits >> 7) & 1)
    modules[7][8] = bool((fbits >> 6) & 1)
    for i in range(6):
        modules[5 - i][8] = bool((fbits >> (5 - i)) & 1)

    # 右上 + 左下副本（ISO/IEC 18004 Figure 25：左下自底向上写 bit 14..8）
    for i in range(8):
        modules[8][size - 1 - i] = bool((fbits >> i) & 1)
    for i in range(7):
        modules[size - 1 - i][8] = bool((fbits >> (14 - i)) & 1)


def _penalty_score(modules: list[list[bool]]) -> int:
    size = len(modules)
    score = 0
    # Rule 1: 连续同色行/列
    for r in range(size):
        run = 1
        for c in range(1, size):
            if modules[r][c] == modules[r][c - 1]:
                run += 1
            else:
                if run >= 5:
                    score += run - 2
                run = 1
        if run >= 5:
            score += run - 2
    for c in range(size):
        run = 1
        for r in range(1, size):
            if modules[r][c] == modules[r - 1][c]:
                run += 1
            else:
                if run >= 5:
                    score += run - 2
                run = 1
        if run >= 5:
            score += run - 2
    # Rule 2: 2x2 同色块
    for r in range(size - 1):
        for c in range(size - 1):
            v = modules[r][c]
            if v == modules[r][c + 1] == modules[r + 1][c] == modules[r + 1][c + 1]:
                score += 3
    # Rule 4: 黑白比例均衡
    dark = sum(1 for row in modules for cell in row if cell)
    total = size * size
    pct = (dark * 100) // total
    score += (abs(pct - 50) // 5) * 10
    return score


def encode_qr_matrix(text: str) -> list[list[bool]]:
    """将 UTF-8 字符串编码为标准 QR Code 布尔矩阵（True=黑块，False=白块）。"""
    payload = text.encode("utf-8")
    if not payload:
        raise ValueError("二维码内容不能为空")
    version = _select_version(len(payload))
    codewords = _encode_codewords(payload, version)
    base_modules, is_func = _build_function_grid(version)
    size = len(base_modules)

    # 按标准之字形顺序写入全部码字位
    bit_idx = 0
    total_bits = len(codewords) * 8
    upward = True
    col = size - 1
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(size - 1, -1, -1) if upward else range(size)
        for row in rows:
            for dc in (0, -1):
                c = col + dc
                if not is_func[row][c]:
                    dark = False
                    if bit_idx < total_bits:
                        cw = codewords[bit_idx >> 3]
                        dark = bool((cw >> (7 - (bit_idx & 7))) & 1)
                        bit_idx += 1
                    base_modules[row][c] = dark
        upward = not upward
        col -= 2

    # 评估 8 种掩码，择优返回最低罚分矩阵
    best_matrix: list[list[bool]] | None = None
    best_score = 10**9
    for mask in range(8):
        cand = [row[:] for row in base_modules]
        for r in range(size):
            for c in range(size):
                if not is_func[r][c] and _mask_bit(mask, r, c):
                    cand[r][c] = not cand[r][c]
        _write_format_info(cand, mask)
        sc = _penalty_score(cand)
        if sc < best_score:
            best_score = sc
            best_matrix = cand
    assert best_matrix is not None
    return best_matrix


def render_qr_svg(
    text: str,
    *,
    border: int = 4,
    dark_color: str = "#0f172a",
    light_color: str = "#ffffff",
    aria_label: str = "手机扫码访问二维码",
) -> str:
    """将文本离线渲染为零外链标准 SVG 二维码字符串。"""
    matrix = encode_qr_matrix(text)
    size = len(matrix)
    margin = max(2, int(border))
    full = size + margin * 2
    parts: list[str] = []
    for r, row in enumerate(matrix):
        y = r + margin
        c = 0
        while c < size:
            if row[c]:
                start = c
                while c < size and row[c]:
                    c += 1
                run_w = c - start
                parts.append(f"M{start + margin} {y}h{run_w}v1h-{run_w}z")
            else:
                c += 1
    path_d = "".join(parts)
    label = escape(aria_label, quote=True)
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {full} {full}" '
        f'role="img" aria-label="{label}" shape-rendering="crispEdges">'
        f'<rect width="{full}" height="{full}" fill="{escape(light_color, quote=True)}"/>'
        f'<path d="{path_d}" fill="{escape(dark_color, quote=True)}"/>'
        "</svg>"
    )
