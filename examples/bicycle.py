# Bicycle built with the catia-mcp helpers: one body per component (frame, fork, wheels,
# handlebar, seat, crankset). Run inside execute_python after bike_helpers.py, e.g.
#   exec(open(r"<repo>/examples/bike_helpers.py").read()); exec(open(r"<repo>/examples/bicycle.py").read())
# Units mm. Ground z=0, riding direction +X, centre plane y=0.

WHEEL_R = 350.0                     # 700c-ish outer tyre radius
REAR = (0.0, WHEEL_R)               # rear axle (x, z)
FRONT = (1020.0, WHEEL_R)           # front axle
BB = (420.0, 290.0)                 # bottom bracket
SEAT = (370.0, 800.0)               # seat cluster (top of seat tube)
HT_BOT = (960.0, 690.0)             # head tube bottom
HT_TOP = (935.0, 810.0)             # head tube top

def build_frame():
    newbody("Frame")
    tube(BB, SEAT, 16, name="SeatTube")
    tube(SEAT, HT_TOP, 15, name="TopTube")
    tube(BB, HT_BOT, 19, name="DownTube")
    tube(HT_BOT, HT_TOP, 22, name="HeadTube")
    for side, y in (("R", 40.0), ("L", -40.0)):
        tube(REAR, BB, 9, y0=y, name=f"ChainStay{side}")
        tube(REAR, SEAT, 8, y0=y, name=f"SeatStay{side}")
    tube_y(BB[0], BB[1], -38, 38, 22, name="BBShell")
    tube_y(REAR[0], REAR[1], -50, 50, 8, name="RearDropouts")

def build_fork():
    newbody("Fork")
    tube_y(HT_BOT[0], HT_BOT[1] - 20, -55, 55, 18, name="ForkCrown")
    for side, y in (("R", 50.0), ("L", -50.0)):
        tube((HT_BOT[0], HT_BOT[1] - 20), FRONT, 12, y0=y, name=f"ForkLeg{side}")
    tube(HT_TOP, (HT_TOP[0] - 6, HT_TOP[1] + 30), 14, name="Steerer")

def build_wheel(name, axle):
    x, z = axle
    newbody(name)
    ring_y(x, z, -14, 14, WHEEL_R - 30, WHEEL_R, name=f"{name}_Tyre")
    ring_y(x, z, -10, 10, WHEEL_R - 50, WHEEL_R - 30, name=f"{name}_Rim")
    tube_y(x, z, -50, 50, 22, name=f"{name}_Hub")
    # one spoke as a thin bar in y=0, then a circular pattern around the axle
    s = sketch("zx", polyline=[(z + 20, x - 1.0), (z + WHEEL_R - 45, x - 1.0),
                               (z + WHEEL_R - 45, x + 1.0), (z + 20, x + 1.0)])
    spoke = pad(s, 1.0, symmetric=True, name=f"{name}_Spoke")
    circ_pattern(spoke, 18, axis="+y", center=(x, 0, z), name=f"{name}_Spokes")

def build_handlebar():
    newbody("Handlebar")
    stem_top = (HT_TOP[0] + 50, HT_TOP[1] + 75)
    tube((HT_TOP[0] - 6, HT_TOP[1] + 30), stem_top, 14, name="Stem")
    tube_y(stem_top[0], stem_top[1], -300, 300, 12, name="Bar")
    for side, (y1, y2) in (("R", (180, 300)), ("L", (-300, -180))):
        tube_y(stem_top[0], stem_top[1], y1, y2, 17, name=f"Grip{side}")

def build_seat():
    newbody("Seat")
    post_top = (SEAT[0] - 25, SEAT[1] + 110)
    tube((SEAT[0] + 2, SEAT[1] - 40), post_top, 13, name="SeatPost")
    pl = plane_offset("xy", post_top[1], name="P_saddle", set_name="Bike_Construction")
    pad(sketch(pl, **rounded_rect(post_top[0] - 130, -75, 270, 150, 45)), 45, name="Saddle")

def build_crankset():
    newbody("Crankset")
    x, z = BB
    tube_y(x, z, -80, 80, 12, name="Axle")
    ring_y(x, z, 55, 61, 0, 105, name="Chainring")
    right_end, left_end = (x + 110, z - 130), (x - 110, z + 130)
    tube(BB, right_end, 11, y0=75, name="CrankR")
    tube(BB, left_end, 11, y0=-75, name="CrankL")
    tube_y(right_end[0], right_end[1], 80, 185, 13, name="PedalR")
    tube_y(left_end[0], left_end[1], -185, -80, 13, name="PedalL")

STEPS = {"frame": build_frame, "fork": build_fork,
         "wheels": lambda: (build_wheel("RearWheel", REAR), build_wheel("FrontWheel", FRONT)),
         "handlebar": build_handlebar, "seat": build_seat, "crankset": build_crankset}
