"""Line drawings of exercises (start and end position) for the workout sheet.

Every drawing is our own SVG, so a sheet can be shared publicly. A guide entry
in a session JSON names one: ``"drawing": "hip_thrust"``. Colors come from the
page's CSS classes, so drawings follow the light and dark theme: the body part
that works and the direction of movement use the accent color.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

Point = tuple[float, float]

TORSO, THIGH, SHIN, UPPER_ARM, FOREARM = 46.0, 36.0, 36.0, 25.0, 25.0
HEAD_DISTANCE, HEAD_RADIUS = 19.0, 9.5
FLOOR_Y = 150.0


@dataclass(frozen=True)
class Frame:
    caption: str
    shapes: list[str] = field(default_factory=list)


def drawing_names() -> frozenset[str]:
    return frozenset(_DRAWINGS)


def render_drawing(name: str) -> list[dict[str, str]]:
    """Frames of one drawing as ``{"svg", "caption"}``, in order of movement."""
    return [
        {
            "svg": '<svg viewBox="0 -28 200 184" role="img" aria-label="'
            + frame.caption
            + '">'
            + "".join(frame.shapes)
            + "</svg>",
            "caption": frame.caption,
        }
        for frame in _DRAWINGS[name]
    ]


def _line(points: list[Point], css: str) -> str:
    path = " ".join(f"{x:.1f},{y:.1f}" for x, y in points)
    return f'<polyline class="{css}" points="{path}"/>'


def _circle(center: Point, radius: float, css: str) -> str:
    x, y = center
    return f'<circle class="{css}" cx="{x:.1f}" cy="{y:.1f}" r="{radius}"/>'


def _box(x1: float, y1: float, x2: float, y2: float) -> str:
    return (
        f'<rect class="d-gear" x="{x1}" y="{y1}" width="{x2 - x1}"'
        f' height="{y2 - y1}" rx="3"/>'
    )


def _floor() -> str:
    return _line([(6, FLOOR_Y), (194, FLOOR_Y)], "d-floor")


def _cable(*points: Point) -> str:
    return _line(list(points), "d-cable")


def _rail(*points: Point) -> str:
    return _line(list(points), "d-rail")


def _weight(center: Point, radius: float = 6.5) -> str:
    return _circle(center, radius, "d-weight")


def _arrow(start: Point, end: Point, bow: float = 0) -> str:
    """Movement arrow; ``bow`` bends it sideways to show an arc."""
    dx, dy = end[0] - start[0], end[1] - start[1]
    length = math.hypot(dx, dy) or 1
    control = (
        (start[0] + end[0]) / 2 - dy / length * bow,
        (start[1] + end[1]) / 2 + dx / length * bow,
    )
    angle = math.atan2(end[1] - control[1], end[0] - control[0])
    wings = [
        (end[0] - 9 * math.cos(angle + turn), end[1] - 9 * math.sin(angle + turn))
        for turn in (0.5, -0.5)
    ]
    return (
        f'<path class="d-arrow" d="M{start[0]:.1f},{start[1]:.1f}'
        f" Q{control[0]:.1f},{control[1]:.1f} {end[0]:.1f},{end[1]:.1f}"
        f" M{wings[0][0]:.1f},{wings[0][1]:.1f} L{end[0]:.1f},{end[1]:.1f}"
        f' L{wings[1][0]:.1f},{wings[1][1]:.1f}"/>'
    )


def _bend(
    base: Point, tip: Point, first: float, second: float, side: int
) -> list[Point]:
    """Place the knee or elbow between ``base`` and ``tip``; ``side`` picks its way."""
    dx, dy = tip[0] - base[0], tip[1] - base[1]
    distance = max(1.0, math.hypot(dx, dy))
    if distance >= first + second:
        scale = (first + second) / distance
        tip = (base[0] + dx * scale, base[1] + dy * scale)
        return [base, ((base[0] + tip[0]) / 2, (base[1] + tip[1]) / 2), tip]
    along = (first**2 - second**2 + distance**2) / (2 * distance)
    offset = math.sqrt(max(0.0, first**2 - along**2)) * side
    ux, uy = dx / distance, dy / distance
    joint = (base[0] + ux * along + uy * offset, base[1] + uy * along - ux * offset)
    return [base, joint, tip]


def _leg(
    hip: Point, ankle: Point, knee: Point | None = None, toe: Point = (12, 3)
) -> list[Point]:
    joints = [hip, knee, ankle] if knee else _bend(hip, ankle, THIGH, SHIN, 1)
    return [*joints, (joints[-1][0] + toe[0], joints[-1][1] + toe[1])]


def _arm(shoulder: Point, hand: Point, elbow: Point | None = None) -> list[Point]:
    if elbow:
        return [shoulder, elbow, hand]
    return _bend(shoulder, hand, UPPER_ARM, FOREARM, -1)


def _shoulder(hip: Point, angle: float) -> Point:
    turn = math.radians(angle)
    return (hip[0] + TORSO * math.cos(turn), hip[1] - TORSO * math.sin(turn))


def _person(
    hip: Point,
    torso: float,
    near_leg: list[Point],
    near_arm: list[Point],
    far_leg: list[Point] | None = None,
    far_arm: list[Point] | None = None,
    head_turn: float = 0,
    curl: float = 0,
    works: tuple[str, ...] = (),
) -> list[str]:
    """Side view. ``torso`` is the hip-to-shoulder angle, 90 = upright."""
    shoulder = _shoulder(hip, torso)
    look = math.radians(torso + head_turn)
    head = (
        shoulder[0] + HEAD_DISTANCE * math.cos(look),
        shoulder[1] - HEAD_DISTANCE * math.sin(look),
    )
    turn = math.radians(torso)
    control = (
        (hip[0] + shoulder[0]) / 2 - math.sin(turn) * curl,
        (hip[1] + shoulder[1]) / 2 - math.cos(turn) * curl,
    )
    spine = (
        f"M{hip[0]:.1f},{hip[1]:.1f} Q{control[0]:.1f},{control[1]:.1f}"
        f" {shoulder[0]:.1f},{shoulder[1]:.1f}"
    )
    shapes = [_line(limb, "d-far") for limb in (far_leg, far_arm) if limb]
    shapes.append(f'<path class="d-torso" d="{spine}"/>')
    if "trunk" in works:
        shapes.append(f'<path class="d-torso d-works" d="{spine}"/>')
    shapes.append(_line([shoulder, head], "d-limb"))
    shapes.append(_circle(head, HEAD_RADIUS, "d-head"))
    shapes.append(_line(near_leg, "d-limb"))
    if "thigh" in works:
        shapes.append(_line(near_leg[:2], "d-limb d-works"))
    if "shin" in works:
        shapes.append(_line(near_leg[1:3], "d-limb d-works"))
    if "glute" in works:
        shapes.append(_circle(hip, 9, "d-spot"))
    shapes.append(_line(near_arm, "d-halo"))
    shapes.append(_line(near_arm, "d-limb"))
    if "upper_arm" in works:
        shapes.append(_line(near_arm[:2], "d-limb d-works"))
    if "shoulder" in works:
        shapes.append(_circle(shoulder, 8, "d-spot"))
    return shapes


def _bulgarian() -> list[Frame]:
    def frame(caption: str, hip: Point, torso: float, *extra: str) -> Frame:
        shoulder = _shoulder(hip, torso)
        hand = (shoulder[0], shoulder[1] + 49)
        return Frame(
            caption,
            [
                _floor(),
                _box(20, 119, 58, FLOOR_Y),
                *_person(
                    hip,
                    torso,
                    _leg(hip, (125, 146)),
                    _arm(shoulder, hand),
                    far_leg=_leg(hip, (52, 113), toe=(-8, 4)),
                    works=("thigh", "glute"),
                ),
                _weight(hand),
                *extra,
            ],
        )

    return [
        frame("Старт: почти весь вес на передней ноге", (106, 77), 82),
        frame(
            "Вниз: заднее колено к полу, спина прямая",
            (97, 108),
            74,
            _arrow((160, 60), (160, 105)),
        ),
    ]


def _step_back_lunge() -> list[Frame]:
    start, low = (110.0, 75.0), (100.0, 107.0)
    top, bottom = _shoulder(start, 90), _shoulder(low, 82)
    return [
        Frame(
            "Старт: стоишь, гантели у бёдер",
            [
                _floor(),
                *_person(
                    start,
                    90,
                    _leg(start, (112, 146)),
                    _arm(top, (112, 78)),
                    far_leg=_leg(start, (106, 146)),
                    works=("thigh",),
                ),
                _weight((112, 80)),
            ],
        ),
        Frame(
            "Шаг назад, колено мягко к полу",
            [
                _floor(),
                *_person(
                    low,
                    82,
                    _leg(low, (125, 146)),
                    _arm(bottom, (bottom[0], bottom[1] + 49)),
                    far_leg=_leg(low, (56, 139), toe=(6, 8)),
                    works=("thigh", "glute"),
                ),
                _weight((bottom[0], bottom[1] + 50)),
                _arrow((92, 20), (45, 20)),
            ],
        ),
    ]


def _bridge(single_leg: bool) -> list[Frame]:
    def frame(caption: str, hip: Point, torso: float, *extra: str) -> Frame:
        shoulder = _shoulder(hip, torso)
        bar = (hip[0] + 2, hip[1] - 14)
        gear = [_box(16, 108, 64, FLOOR_Y)]
        if not single_leg:
            gear.append(_rail((bar[0], -20), (bar[0], FLOOR_Y)))
        shapes = [
            _floor(),
            *gear,
            *_person(
                hip,
                torso,
                _leg(hip, (136, 146)),
                _arm(shoulder, (hip[0] - 6, hip[1] - 10))
                if not single_leg
                else [shoulder, (shoulder[0] - 4, shoulder[1] + 3), (24, 104)],
                far_leg=_leg(hip, (hip[0] + 34, hip[1] - 20)) if single_leg else None,
                head_turn=-28,
                works=("glute",),
            ),
        ]
        if not single_leg:
            shapes.append(_weight(bar, 10))
        return Frame(caption, [*shapes, *extra])

    top = "Вверх: таз на одной линии с плечами и коленом, пауза 2 секунды"
    return [
        frame("Старт: лопатки на скамье, таз внизу", (93, 129), 146),
        frame(top, (102, 102), 180, _arrow((170, 135), (170, 90))),
    ]


def _seat() -> list[str]:
    return [_box(46, 95, 96, 103), _box(40, 34, 48, 103), _rail((66, 103), (66, 150))]


def _leg_machine(curl: bool) -> list[Frame]:
    hip, knee = (62.0, 86.0), (98.0, 86.0)
    straight, bent = (133.0, 91.0), (94.0, 121.0)
    shoulder = _shoulder(hip, 96)

    def frame(caption: str, ankle: Point, toe: Point, *extra: str) -> Frame:
        shin = (ankle[0] - knee[0], ankle[1] - knee[1])
        side = 1 if curl else -1
        roller = (
            ankle[0] - shin[0] * 0.12 - shin[1] / 36 * 11 * side,
            ankle[1] - shin[1] * 0.12 + shin[0] / 36 * 11 * side,
        )
        return Frame(
            caption,
            [
                _floor(),
                *_seat(),
                *([_box(78, 68, 102, 76)] if curl else []),
                *_person(
                    hip,
                    96,
                    _leg(hip, ankle, knee, toe),
                    _arm(shoulder, (72, 90)),
                    works=("thigh",),
                ),
                _circle(knee, 3.5, "d-axis"),
                _weight(roller),
                *extra,
            ],
        )

    if curl:
        return [
            frame("Старт: ноги вперёд, колено напротив оси", straight, (4, -12)),
            frame(
                "Пятки вниз и под себя, назад 3–4 секунды",
                bent,
                (12, 3),
                _arrow((150, 100), (120, 135), 10),
            ),
        ]
    return [
        frame("Старт: валик над стопой, колено напротив оси", bent, (12, 3)),
        frame(
            "Вверх почти до прямой, без щелчка в колене",
            straight,
            (4, -12),
            _arrow((120, 135), (152, 100), -10),
        ),
    ]


def _romanian_deadlift() -> list[Frame]:
    start, low = (100.0, 75.0), (80.0, 81.0)
    top, bottom = _shoulder(start, 90), _shoulder(low, 16)
    return [
        Frame(
            "Старт: гантели у бёдер, колени мягкие",
            [
                _floor(),
                *_person(
                    start,
                    90,
                    _leg(start, (103, 146)),
                    _arm(top, (108, 76)),
                    works=("thigh",),
                ),
                _weight((108, 79)),
            ],
        ),
        Frame(
            "Таз назад, спина ровная, гантели вдоль ног",
            [
                _floor(),
                *_person(
                    low,
                    16,
                    _leg(low, (103, 146)),
                    _arm(bottom, (117, 116)),
                    works=("thigh", "glute"),
                ),
                _weight((117, 119)),
                _arrow((60, 80), (28, 80)),
            ],
        ),
    ]


def _cable_crunch() -> list[Frame]:
    hip = (88.0, 112.0)
    leg = [hip, (96.0, 146.0), (60.0, 146.0), (50.0, 142.0)]
    top, bottom = _shoulder(hip, 78), _shoulder(hip, 22)
    column = _rail((172, -22), (172, FLOOR_Y))
    return [
        Frame(
            "Старт: на коленях, канат у висков",
            [
                _floor(),
                column,
                _cable((168, -18), (112, 50)),
                *_person(hip, 78, leg, [top, (120, 76), (111, 52)], works=("trunk",)),
            ],
        ),
        Frame(
            "Рёбра к тазу: спина круглая, таз на месте",
            [
                _floor(),
                column,
                _cable((168, -18), (146, 104)),
                *_person(
                    hip,
                    22,
                    leg,
                    [bottom, (124, 118), (146, 106)],
                    head_turn=-55,
                    curl=20,
                    works=("trunk",),
                ),
                _arrow((100, 34), (146, 66), -14),
            ],
        ),
    ]


def _reverse_crunch() -> list[Frame]:
    start, up = (112.0, 140.0), (106.0, 128.0)
    return [
        Frame(
            "Старт: поясница прижата, колени над тазом",
            [
                _floor(),
                *_person(
                    start,
                    180,
                    [start, (114, 104), (149, 108), (155, 98)],
                    [(66, 140), (88, 145), (108, 146)],
                    works=("trunk",),
                ),
            ],
        ),
        Frame(
            "Колени к груди, таз чуть отрывается от пола",
            [
                _floor(),
                *_person(
                    up,
                    195,
                    [up, (82, 101), (116, 91), (120, 80)],
                    [(62, 140), (86, 145), (106, 147)],
                    curl=-5,
                    works=("trunk",),
                ),
                _arrow((150, 80), (124, 58), -8),
            ],
        ),
    ]


def _lying_on_side(upper_leg: list[Point], lower_leg: list[Point]) -> list[str]:
    """Front view: head on the left, resting on the lower arm."""
    return [
        _line([(62, 132), (38, 143), (22, 134)], "d-far"),
        _line(lower_leg, "d-far"),
        '<path class="d-torso d-wide" d="M62,126 L108,128"/>',
        _circle((36, 126), HEAD_RADIUS, "d-head"),
        _line(upper_leg, "d-limb"),
    ]


def _side_lying_rotation() -> list[Frame]:
    legs = (
        [(108.0, 124.0), (142.0, 130.0), (172.0, 142.0)],
        [(108.0, 134.0), (140.0, 142.0), (168.0, 146.0)],
    )

    def frame(caption: str, hand: Point, *extra: str) -> Frame:
        return Frame(
            caption,
            [
                _floor(),
                *_lying_on_side(*legs),
                _box(80, 110, 98, 116),
                _line([(64, 114), (90, 106), hand], "d-halo"),
                _line([(64, 114), (90, 106), hand], "d-limb"),
                _circle((64, 114), 8, "d-spot"),
                _weight(hand),
                *extra,
            ],
        )

    return [
        frame("Старт: локоть на боку, кисть у живота", (97, 134)),
        frame(
            "Кисть вверх, локоть не отрывается",
            (96, 79),
            _arrow((122, 116), (118, 78), 8),
        ),
    ]


def _assisted_pull_up() -> list[Frame]:
    def frame(caption: str, hip: Point, hand_elbow: Point | None, *extra: str) -> Frame:
        shoulder = _shoulder(hip, 90)
        knee = (hip[0] + 6, hip[1] + 35)
        return Frame(
            caption,
            [
                _floor(),
                _rail((150, -22), (150, FLOOR_Y)),
                _rail((104, -14), (150, -14)),
                _rail((104, knee[1] + 9), (150, knee[1] + 9)),
                _box(82, knee[1] + 5, 122, knee[1] + 12),
                *_person(
                    hip,
                    90,
                    [hip, knee, (72, knee[1] + 1), (62, knee[1] - 3)],
                    _arm(shoulder, (112, -12), hand_elbow),
                    works=("trunk",),
                ),
                *extra,
            ],
        )

    return [
        frame("Старт: колени на платформе, лопатки вниз", (98, 80), None),
        frame(
            "Подбородок к рукам, локти вниз",
            (98, 54),
            (110, 22),
            _arrow((40, 90), (40, 45)),
        ),
    ]


def _lat_pulldown() -> list[Frame]:
    hip = (82.0, 104.0)

    def frame(caption: str, torso: float, hand: Point, *extra: str) -> Frame:
        shoulder = _shoulder(hip, torso)
        return Frame(
            caption,
            [
                _floor(),
                _rail((165, -22), (165, FLOOR_Y)),
                _rail((98, -22), (165, -22)),
                _cable((98, -22), hand),
                _box(60, 112, 100, 119),
                _rail((80, 119), (80, FLOOR_Y)),
                *_person(
                    hip,
                    torso,
                    _leg(hip, (118, 144)),
                    _arm(shoulder, hand),
                    works=("trunk",),
                ),
                _weight((112, 90), 6),
                _weight(hand, 4),
                *extra,
            ],
        )

    return [
        frame("Старт: руки вверх, бёдра под валиком", 90, (98, 12)),
        frame("К верху груди, локти вниз", 99, (94, 58), _arrow((132, 10), (132, 55))),
    ]


def _chest_press_machine() -> list[Frame]:
    return _seated_press(
        "Старт: ручки на уровне середины груди",
        "Вперёд, лопатки прижаты к спинке",
        (90, 66),
        (117, 66),
        (62, 82),
        (131, 66),
        (160, 66),
        (122, 118),
        "trunk",
    )


def _shoulder_press(machine: bool) -> list[Frame]:
    return _seated_press(
        "Старт: ладони у плеч, локти чуть впереди",
        "Вверх, спина и затылок на спинке",
        (91, 57),
        (84, 9),
        (83, 80),
        (125, 45),
        (125, 5),
        (128, 40) if machine else None,
        "shoulder",
    )


def _seated_press(
    start_caption: str,
    end_caption: str,
    start_hand: Point,
    end_hand: Point,
    start_elbow: Point,
    arrow_start: Point,
    arrow_end: Point,
    pivot: Point | None,
    works: str,
) -> list[Frame]:
    hip = (74.0, 104.0)
    shoulder = _shoulder(hip, 94)

    def frame(caption: str, hand: Point, elbow: Point | None, *extra: str) -> Frame:
        return Frame(
            caption,
            [
                _floor(),
                _box(56, 112, 100, 119),
                _box(50, 26, 58, 119),
                _rail((76, 119), (76, FLOOR_Y)),
                *(
                    [_rail(hand, pivot), _rail(pivot, (pivot[0], FLOOR_Y))]
                    if pivot
                    else []
                ),
                *_person(
                    hip,
                    94,
                    _leg(hip, (112, 144)),
                    _arm(shoulder, hand, elbow),
                    works=(works,),
                ),
                _weight(hand, 4 if pivot else 6.5),
                *extra,
            ],
        )

    return [
        frame(start_caption, start_hand, start_elbow),
        frame(end_caption, end_hand, None, _arrow(arrow_start, arrow_end)),
    ]


def _push_up() -> list[Frame]:
    high, low = (92.0, 116.0), (92.0, 134.0)
    return [
        Frame(
            "Старт: тело — прямая линия",
            [
                _floor(),
                *_person(
                    high,
                    20,
                    _leg(high, (23, 138), toe=(3, 10)),
                    _arm(_shoulder(high, 20), (136, 147)),
                    works=("trunk",),
                ),
            ],
        ),
        Frame(
            "Вниз: локти назад, таз не провисает",
            [
                _floor(),
                *_person(
                    low,
                    3,
                    _leg(low, (22, 141), toe=(3, 7)),
                    [_shoulder(low, 3), (116, 117), (127, 147)],
                    works=("trunk",),
                ),
                _arrow((172, 80), (172, 118)),
            ],
        ),
    ]


def _from_above(
    hands: tuple[Point, Point], elbows: tuple[Point | None, Point | None]
) -> list[str]:
    """Top view: the person looks up the page, left arm on the left."""
    left, right = (78.0, 94.0), (122.0, 94.0)
    left_arm = [left, elbows[0], hands[0]] if elbows[0] else [left, hands[0]]
    right_arm = [right, elbows[1], hands[1]] if elbows[1] else [right, hands[1]]
    return [
        _line(left_arm, "d-limb"),
        _line(right_arm, "d-limb"),
        '<path class="d-torso d-wide" d="M80,96 L120,96"/>',
        _circle((100, 92), 11, "d-head"),
        '<path class="d-limb" d="M97,80 L100,75 L103,80"/>',
    ]


def _reverse_fly_machine(back_support: bool) -> list[Frame]:
    pad = _box(76, 108, 124, 116) if back_support else _box(82, 60, 118, 68)
    support = "спина на спинке" if back_support else "грудь на упоре"

    def frame(caption: str, hands: tuple[Point, Point], *extra: str) -> Frame:
        return Frame(
            caption,
            [
                pad,
                *_from_above(hands, (None, None)),
                _circle((78, 96), 8, "d-spot"),
                _circle((122, 96), 8, "d-spot"),
                _weight(hands[0], 4.5),
                _weight(hands[1], 4.5),
                *extra,
            ],
        )

    return [
        frame(f"Вид сверху. Старт: руки вперёд, {support}", ((88, 44), (112, 44))),
        frame(
            "Руки в стороны до линии плеч"
            if back_support
            else "Руки в стороны, лопатки сходятся",
            ((28, 88), (172, 88)),
            _arrow((72, 34), (34, 66), 10),
            _arrow((128, 34), (166, 66), -10),
        ),
    ]


def _standing_cable(
    hip: Point,
    start: list[Point],
    end: list[Point],
    anchor: Point,
    captions: tuple[str, str],
    arrow: str,
    works: str,
) -> list[Frame]:
    def frame(caption: str, arm: list[Point], *extra: str) -> Frame:
        return Frame(
            caption,
            [
                _floor(),
                _rail((anchor[0] + 4, -22), (anchor[0] + 4, FLOOR_Y)),
                _cable(anchor, arm[-1]),
                *_person(
                    hip,
                    90,
                    _leg(hip, (hip[0] + 6, 146)),
                    arm,
                    far_leg=_leg(hip, (hip[0] - 12, 146)),
                    works=(works,),
                ),
                _weight(arm[-1], 4),
                *extra,
            ],
        )

    return [frame(captions[0], start), frame(captions[1], end, arrow)]


def _face_pull() -> list[Frame]:
    shoulder = (76.0, 29.0)
    return _standing_cable(
        (76, 75),
        [shoulder, (101, 25), (125, 20)],
        [shoulder, (55, 20), (77, 6)],
        (170, 14),
        (
            "Старт: руки вперёд, канат на уровне лица",
            "Канат к лицу, локти в стороны и назад",
        ),
        _arrow((140, 40), (102, 40)),
        "shoulder",
    )


def _triceps_pushdown() -> list[Frame]:
    shoulder = (90.0, 29.0)
    return _standing_cable(
        (90, 75),
        [shoulder, (91, 54), (114, 45)],
        [shoulder, (91, 54), (101, 77)],
        (128, -20),
        ("Старт: локти прижаты к бокам", "Вниз, двигается только предплечье"),
        _arrow((152, 40), (152, 80)),
        "upper_arm",
    )


def _biceps_curl() -> list[Frame]:
    hip, shoulder = (96.0, 75.0), (96.0, 29.0)

    def frame(caption: str, hand: Point, *extra: str) -> Frame:
        return Frame(
            caption,
            [
                _floor(),
                *_person(
                    hip,
                    90,
                    _leg(hip, (100, 146)),
                    [shoulder, (96, 54), hand],
                    far_leg=_leg(hip, (90, 146)),
                    works=("upper_arm",),
                ),
                _weight(hand),
                *extra,
            ],
        )

    return [
        frame("Старт: локоть у корпуса, рука чуть согнута", (103, 78)),
        frame(
            "Вверх, локоть стоит на месте", (113, 36), _arrow((132, 78), (136, 40), 8)
        ),
    ]


def _goblet_squat() -> list[Frame]:
    start, low = (96.0, 75.0), (80.0, 113.0)

    def frame(caption: str, hip: Point, torso: float, *extra: str) -> Frame:
        shoulder = _shoulder(hip, torso)
        hand = (shoulder[0] + 15, shoulder[1] + 12)
        return Frame(
            caption,
            [
                _floor(),
                *_person(
                    hip,
                    torso,
                    _leg(hip, (102, 146)),
                    _arm(shoulder, hand),
                    works=("thigh",),
                ),
                _weight(hand, 7.5),
                *extra,
            ],
        )

    return [
        frame("Старт: гантель вертикально у груди", start, 90),
        frame(
            "Таз вниз между пяток, грудь открыта",
            low,
            66,
            _arrow((160, 70), (160, 115)),
        ),
    ]


def _calf_raise() -> list[Frame]:
    def frame(caption: str, ankle: Point, *extra: str) -> Frame:
        hip = (ankle[0] + 1, ankle[1] - 71.5)
        shoulder = _shoulder(hip, 90)
        toe = (118 - ankle[0], 134 - ankle[1])
        hanging = (shoulder[0] - 4, shoulder[1] + 49)
        return Frame(
            caption,
            [
                _floor(),
                _box(106, 137, 160, FLOOR_Y),
                _rail((150, 10), (150, 137)),
                *_person(
                    hip,
                    90,
                    _leg(hip, ankle, toe=toe),
                    _arm(shoulder, hanging),
                    far_leg=_leg(hip, (hip[0] - 24, hip[1] + 58)),
                    far_arm=_arm(shoulder, (148, 40)),
                    works=("shin",),
                ),
                _weight(hanging),
                *extra,
            ],
        )

    return [
        frame("Старт: носок на ступеньке, пятка чуть ниже", (102, 140)),
        frame(
            "Вверх до конца, вниз 2 секунды", (107, 121), _arrow((60, 140), (60, 105))
        ),
    ]


def _lateral_raise() -> list[Frame]:
    def frame(caption: str, reach: float, hand_y: float, *extra: str) -> Frame:
        hands = ((82 - reach, hand_y), (118 + reach, hand_y))
        mid_y = (30 + hand_y) / 2
        return Frame(
            caption,
            [
                _floor(),
                _line([(91, 76), (89, 111), (87, 147)], "d-limb"),
                _line([(109, 76), (111, 111), (113, 147)], "d-limb"),
                '<path class="d-torso d-wide" d="M100,38 L100,72"/>',
                _line([(82, 30), (118, 30)], "d-limb"),
                _line([(82, 30), (82 - reach * 0.55, mid_y - 1), hands[0]], "d-limb"),
                _line([(118, 30), (118 + reach * 0.55, mid_y - 1), hands[1]], "d-limb"),
                _circle((82, 30), 8, "d-spot"),
                _circle((118, 30), 8, "d-spot"),
                _circle((100, 11), HEAD_RADIUS, "d-head"),
                _weight(hands[0]),
                _weight(hands[1]),
                *extra,
            ],
        )

    return [
        frame("Вид спереди. Старт: гантели у бёдер", 7, 78),
        frame(
            "В стороны до уровня плеч, не выше",
            48,
            36,
            _arrow((56, 82), (32, 54), 6),
            _arrow((144, 82), (168, 54), -6),
        ),
    ]


def _pallof_press() -> list[Frame]:
    def frame(
        caption: str, hand_y: float, elbows: tuple[Point, Point], *extra: str
    ) -> Frame:
        hands = ((97.0, hand_y), (103.0, hand_y))
        return Frame(
            caption,
            [
                _rail((190, 50), (190, 130)),
                _cable((188, 90), hands[1]),
                *_from_above(hands, elbows),
                _weight((100, hand_y), 4.5),
                *extra,
            ],
        )

    return [
        frame("Вид сверху. Блок сбоку, руки у груди", 66, ((66, 78), (134, 78))),
        frame(
            "Руки вперёд, корпус не поворачивается",
            38,
            ((85, 66), (115, 66)),
            _arrow((60, 62), (60, 24)),
        ),
    ]


def _cable_external_rotation() -> list[Frame]:
    def frame(caption: str, hand: Point, *extra: str) -> Frame:
        return Frame(
            caption,
            [
                _rail((190, 40), (190, 130)),
                _cable((188, 66), hand),
                _line([(122, 94), (128, 112)], "d-limb"),
                _line([(74, 92), hand], "d-limb"),
                '<path class="d-torso d-wide" d="M80,96 L120,96"/>',
                _circle((100, 92), 11, "d-head"),
                '<path class="d-limb" d="M97,80 L100,75 L103,80"/>',
                _circle((74, 94), 8, "d-spot"),
                _weight(hand, 4.5),
                *extra,
            ],
        )

    return [
        frame("Вид сверху. Старт: левый локоть у бока, кисть у живота", (101, 62)),
        frame("Кисть наружу, локоть прижат", (46, 62), _arrow((92, 40), (50, 40), -8)),
    ]


def _side_plank() -> list[Frame]:
    def frame(caption: str, hip: Point, *extra: str) -> Frame:
        return Frame(
            caption,
            [
                _floor(),
                _line([(62, 108), (62, 145), (86, 146)], "d-limb"),
                '<path class="d-torso d-wide d-works"'
                f' d="M62,108 L{hip[0]},{hip[1]}"/>',
                _circle((46, 96), HEAD_RADIUS, "d-head"),
                _line([hip, (138, 143), (170, 143)], "d-limb"),
                *extra,
            ],
        )

    return [
        frame("Старт: локоть под плечом, колени согнуты", (104, 138)),
        frame(
            "Таз вверх: плечи, таз и колени в линию",
            (101, 126),
            _arrow((120, 105), (120, 78)),
        ),
    ]


def _side_lying_abduction() -> list[Frame]:
    lower = [(108.0, 134.0), (138.0, 142.0), (162.0, 146.0)]
    return [
        Frame(
            "Старт: нижняя нога согнута, верхняя прямая",
            [
                _floor(),
                *_lying_on_side([(108, 126), (144, 129), (180, 132)], lower),
                _circle((108, 124), 9, "d-spot"),
            ],
        ),
        Frame(
            "Верхнюю вверх и чуть назад, пауза 2 секунды",
            [
                _floor(),
                *_lying_on_side([(108, 126), (141, 110), (174, 94)], lower),
                _circle((108, 124), 9, "d-spot"),
                _arrow((188, 124), (186, 92), 5),
            ],
        ),
    ]


def _side_lying_adduction() -> list[Frame]:
    upper = [(108.0, 124.0), (134.0, 100.0), (128.0, 145.0)]

    def frame(caption: str, ankle_y: float, *extra: str) -> Frame:
        lower = [(108.0, 134.0), (144.0, (138 + ankle_y) / 2), (181.0, ankle_y)]
        return Frame(
            caption,
            [
                _floor(),
                *_lying_on_side(upper, lower),
                _line(lower, "d-limb"),
                _line(lower[:2], "d-limb d-works"),
                *extra,
            ],
        )

    return [
        frame("Старт: верхняя нога стоит впереди", 145),
        frame(
            "Нижнюю прямую вверх, пауза 1 секунда", 122, _arrow((190, 146), (190, 112))
        ),
    ]


def _dumbbell_bench() -> list[Frame]:
    hip, shoulder = (112.0, 102.0), (66.0, 102.0)

    def frame(caption: str, arm: list[Point], *extra: str) -> Frame:
        return Frame(
            caption,
            [
                _floor(),
                _box(34, 109, 122, 116),
                _rail((50, 116), (50, FLOOR_Y)),
                _rail((110, 116), (110, FLOOR_Y)),
                *_person(hip, 180, _leg(hip, (140, 146)), arm, works=("trunk",)),
                _weight(arm[-1]),
                *extra,
            ],
        )

    return [
        frame(
            "Старт: локоть чуть ниже скамьи, ладони друг к другу",
            [shoulder, (84, 119), (80, 90)],
        ),
        frame(
            "Вверх над плечами, без щелчка в локте",
            [shoulder, (70, 78), (68, 54)],
            _arrow((104, 82), (104, 48)),
        ),
    ]


def _chest_supported_row() -> list[Frame]:
    hip = (74.0, 104.0)
    shoulder = _shoulder(hip, 86)

    def frame(caption: str, arm: list[Point], *extra: str) -> Frame:
        return Frame(
            caption,
            [
                _floor(),
                _box(54, 112, 96, 119),
                _rail((74, 119), (74, FLOOR_Y)),
                _box(87, 62, 94, 92),
                _rail((94, 86), (140, 86), (140, FLOOR_Y)),
                _cable(arm[-1], (168, 74)),
                _rail((170, 20), (170, FLOOR_Y)),
                *_person(hip, 86, _leg(hip, (110, 144)), arm, works=("trunk",)),
                _weight(arm[-1], 4.5),
                *extra,
            ],
        )

    return [
        frame("Старт: грудь на упоре, руки вперёд", [shoulder, (101, 65), (126, 72)]),
        frame(
            "Лопатки, потом локти назад",
            [shoulder, (57, 74), (82, 78)],
            _arrow((140, 48), (100, 48)),
        ),
    ]


def _one_arm_row() -> list[Frame]:
    hip = (76.0, 76.0)
    shoulder = _shoulder(hip, 6)

    def frame(caption: str, arm: list[Point], *extra: str) -> Frame:
        return Frame(
            caption,
            [
                _floor(),
                _box(44, 112, 154, 119),
                _rail((58, 119), (58, FLOOR_Y)),
                _rail((142, 119), (142, FLOOR_Y)),
                *_person(
                    hip,
                    6,
                    _leg(hip, (66, 146)),
                    arm,
                    far_leg=[hip, (84, 109), (50, 109)],
                    far_arm=[shoulder, (131, 92), (132, 111)],
                    works=("trunk",),
                ),
                _weight(arm[-1]),
                *extra,
            ],
        )

    return [
        frame(
            "Старт: рука и колено на скамье, спина ровная",
            [shoulder, (118, 96), (114, 124)],
        ),
        frame(
            "Локоть к карману",
            [shoulder, (97, 58), (98, 86)],
            _arrow((168, 116), (168, 76)),
        ),
    ]


def _chin_tuck() -> list[Frame]:
    def frame(caption: str, x: float, *extra: str) -> Frame:
        return Frame(
            caption,
            [
                '<path class="d-torso d-wide" d="M84,150 L84,112"/>',
                _line([(84, 108), (x, 62)], "d-torso"),
                _circle((x, 42), 27, "d-head"),
                f'<path class="d-limb" d="M{x + 26},38 L{x + 33},46 L{x + 25},48"/>',
                *extra,
            ],
        )

    return [
        frame("Старт: смотришь прямо", 104),
        frame("Голова назад, как второй подбородок", 86, _arrow((160, 62), (126, 62))),
    ]


_DRAWINGS: dict[str, list[Frame]] = {
    "assisted_pull_up": _assisted_pull_up(),
    "biceps_curl": _biceps_curl(),
    "bulgarian": _bulgarian(),
    "cable_crunch": _cable_crunch(),
    "cable_external_rotation": _cable_external_rotation(),
    "calf_raise": _calf_raise(),
    "chest_press_machine": _chest_press_machine(),
    "chest_supported_row": _chest_supported_row(),
    "chin_tuck": _chin_tuck(),
    "dumbbell_bench": _dumbbell_bench(),
    "dumbbell_shoulder_press": _shoulder_press(machine=False),
    "face_pull": _face_pull(),
    "goblet_squat": _goblet_squat(),
    "hip_thrust": _bridge(single_leg=False),
    "lat_pulldown": _lat_pulldown(),
    "lateral_raise": _lateral_raise(),
    "leg_curl": _leg_machine(curl=True),
    "leg_extension": _leg_machine(curl=False),
    "one_arm_row": _one_arm_row(),
    "pallof_press": _pallof_press(),
    "push_up": _push_up(),
    "reverse_crunch": _reverse_crunch(),
    "reverse_fly_back_support": _reverse_fly_machine(back_support=True),
    "reverse_fly_machine": _reverse_fly_machine(back_support=False),
    "romanian_deadlift": _romanian_deadlift(),
    "shoulder_press_machine": _shoulder_press(machine=True),
    "side_lying_abduction": _side_lying_abduction(),
    "side_lying_adduction": _side_lying_adduction(),
    "side_lying_rotation": _side_lying_rotation(),
    "side_plank": _side_plank(),
    "single_leg_hip_thrust": _bridge(single_leg=True),
    "step_back_lunge": _step_back_lunge(),
    "triceps_pushdown": _triceps_pushdown(),
}
