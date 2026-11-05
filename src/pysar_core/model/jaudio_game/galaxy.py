"""Store Super Mario Galaxy music states and stage assignments.

profiles.py parses this text when constructing the Galaxy profile. Numeric rows retain the game's state values.
Descriptions record known triggers and the resulting track or stream changes.
"""

MUTE_STATES = """
@ BGM_GALAXY_01
: BMS Tracks 1 & 2 ON/OFF - Allows playing BMS Tracks 1 & 2 on top of AST
: Track 1
2000000000000000 FE 00
2000000000000000 FE 00
2000000000000000 FE 00
2110000000000000 FE 00 ?
2000000000000000 FE 00
2000000000000000 FE 00
2000000000000000 FE 00
2000000000000000 FE 00
@ BGM_BOSS_02_A
: BMS Tracks ADD & AST Track 1 ADD - Allows toggling BMS Tracks & AST Track
: 1 when entering or leaving Megaleg
2111111111111100 00 00 Initiated
2111111111111100 00 00 Off Megaleg
2111111111111100 00 00
2888888880088800 FE 00 On Megaleg
2111111111111100 00 00
2111111111111100 00 00
2111111111111100 00 00
2111111111111100 00 00
@ BGM_GALAXY_03
: AST Tracks XOR + BMS Track 1 ON/OFF - Will either switch AST Tracks based
: on being underwater or allows playing BMS Track 1 on top of AST Track 1
: based on riding Koopa Shells. Both states can be combined
2000000000000000 FE 00 Initiated
2000000000000000 FE 00 Normal
2000000000000000 FE 00
2000000000000000 FE 00
2100000000000000 FE 00 Normal + Koopa Shell Drums
2000000000000000 00 FE Underwater
2100000000000000 00 FE Underwater + Koopa Shell Drums
2000000000000000 FE 00
@ BGM_GALAXY_04
: AST Tracks XOR - Will switch AST Tracks based on being underwater
2000000000000000 FE 00 Initiated
2000000000000000 FE 00 Normal
2000000000000000 FE 00
2000000000000000 FE 00
2000000000000000 FE 00
2000000000000000 00 90 Underwater
2000000000000000 00 90
2000000000000000 FE 90
@ BGM_GALAXY_05
: AST Track 1 ON/OFF - Allows toggling AST Track 1 based on being inside
: BgmProhibitArea
2000000000000000 FE 00 Normal
2000000000000000 FE 00 Leave BgmProhibitArea (unused)
2000000000000000 FE 00
2000000000000000 FE 00
2000000000000000 FE 00
2000000000000000 FE 00
2000000000000000 FE 00
2000000000000000 00 00 BgmProhibitArea (unused)
@ BGM_ASTRO_DOME
: AST Track 2 ADD & BMS Tracks ON/OFF - Allows playing AST Track 2 on top of
: AST Track 1 and playing BMS Tracks on top of the AST Tracks based on
: interaction with the Galaxy Map
2000000000000000 FE 00 Normal
2777770000000000 FE 00 Leave Map view
2777770000000000 FE CA Map view
2000770000000000 FF FF Stop Map panning
2111770000000000 FF FF Map panning
2777000000000000 FF FF Galaxy deselected
2777110000000000 FF FF Galaxy selected
2000000000000000 00 00
@ BGM_GALAXY_11
: AST Tracks XOR - Allows for changing which AST Track is playing based on a
: ChangeBgmCube
2000000000000000 FE 00 Initiated
2000000000000000 FE 00 Normal
2000000000000000 FE 00
2000000000000000 FE 00
2000000000000000 FE 00
2000000000000000 FE 00
2000000000000000 FE 00
2000000000000000 00 BA ChangeBgmCube
@ BGM_FILE_SELECT
: BMS Track 1 ON/OFF - Allowes playing BMS Track 1 on top of AST Track 1
: based on selecting a file
2800000000000000 FE 00 Initiated
2700000000000000 FE 00
2700000000000000 FE 00
2700000000000000 FE 00
2700000000000000 FE 00
2800000000000000 FE 00 Normal
2100000000000000 FE 00 Normal + Drums
2800000000000000 00 00
@ BGM_ASTRO_DOME_2
: BMS Tracks ON/OFF - Allows playing BMS Tracks on top of the AST Track
: based on interaction with the Galaxy Map
2000000000000000 FE 00 Normal
2777770000000000 FE 00 Leave Map view
2777770000000000 FE 00 Map view
2000000000000000 FE 00 Stop Map panning
2111770000000000 FE 00 Map panning
2777000000000000 FE 00 Galaxy deselected
2777110000000000 FE 00 Galaxy selected
2000000000000000 FE 00
@ BGM_BOSS_KOOPA
: AST Track 2 ADD & BMS Tracks ON/OFF - Allows playing AST Track 2 on top of
: AST Track 1 and playing BMS Tracks on top of the AST Tracks based on
: interaction with Bowser
2000000000000000 FC 00 Initiated
2000000000000000 FC 00 Normal (after burn/stun/impact)
2001000000000000 FC F0 Bowser burning/fleeing
2111110000000000 FC F0 Bowser spinning/stunned
2001001100000000 FC F0 Bowser impact/damage (briefly)
2000000000000000 FC 00
2000000000000000 FC 00
2000000000000000 FC 00
@ BGM_RACE_02
: AST Track 2 ADD - Allows playing AST Track 2 on top of AST Track 1 based
: on approaching to Spooky Speedster
2000000000000000 FE 00 Initiated
2000000000000000 FE 00 Normal
2000000000000000 FE C0 Speedster encounter
2000000000000000 FE 00
2000000000000000 FE 00
2000000000000000 FE 00
2000000000000000 FE 00
2000000000000000 FE 00
@ BGM_GALAXY_16
: AST Tracks XOR - Allows for changing which AST Track is playing based on a
: ChangeBgmCube
2000000000000000 FE 00
2000000000000000 FE 00 Normal
2000000000000000 00 F8 BgmChangeArea
2000000000000000 FE 00
2000000000000000 FE 00
2000000000000000 FE 00
2000000000000000 FE 00
2000000000000000 FE 00
@ BGM_TAMAKORO
: BMS Tracks ADD - Allows toggling BMS Tracks based on the speed of the
: Starball
2111111111100000 00 00 Initiated
2000000000011000 00 00 Standstill Starball
2111111111100000 00 00 Slow Starball
2111111111100010 00 00 Normal Starball
2111111111100010 00 00 Fast Starball
2000000000000000 00 00
2000000000000000 00 00
2000000000000000 FE 00
@ BGM_GALAXY_24
: AST Track 2 ADD & BMS Track 1 ON/OFF - Allows playing AST Track 2 on top
: of AST Track 1 and playing BMS Track 1 top of the AST Tracks based on
: interaction with Star Bunnies
2000000000000000 FE 00 Normal
2000000000000000 FE 00
2000000000000000 FE FE Bunny chase
2100000000000000 FE FE Bunny fleeing
2000000000000000 00 00
2000000000000000 00 00
2000000000000000 00 00
2000000000000000 00 00
@ BGM_BOSS_09_A
: AST TRack 2 ADD - Allows playing AST Track 2 on top of AST Track 1 based
: on interaction with Bouldergeist or Kingfin
2000000000000000 FE 00 Initiated
2000000000000000 FE 00 After impact
2000000000000000 FE E2 Critical/Approach
2000000000000000 FE 00
2000000000000000 00 00
2000000000000000 00 00
2000000000000000 00 00
2000000000000000 00 00
@ BGM_BOSS_09_B
: AST TRack 2 ADD - Allows playing AST Track 2 on top of AST Track 1 based
: on interaction with Bouldergeist or Kingfin
2000000000000000 FE 00 Initiated
2000000000000000 FE 00 After impact
2000000000000000 FE E2 Critical/Approach
2000000000000000 FE 00
2000000000000000 00 00
2000000000000000 00 00
2000000000000000 00 00
2000000000000000 00 00
@ BGM_ASTRO_DOME_LOFT
: AST Tracks XOR & BMS Tracks ON/OFF - Allows for changing which AST Track
: is playing and playing BMS Tracks on top of the AST Track based on
: interaction with the Galaxy Map
2000000000000000 FE 00 Normal
2777770000000000 FE 00 Leave Map view
2777770000000000 00 CA Map view
2000770000000000 FF FF Stop Map panning
2111770000000000 FF FF Map panning
2777000000000000 FF FF Galaxy deselected
2777110000000000 FF FF Galaxy selected
2000000000000000 00 00
@ BGM_TAMAKORO_2
: BMS Tracks ADD - Allows toggling BMS Tracks based on the speed of the
: Starball
2111111111100000 00 00 Initiated
2000000000011000 00 00 Standstill Starball
2111111111100000 00 00 Slow Starball
2111111111100010 00 00 Normal Starball
2111111111100010 00 00 Fast Starball
2000000000000000 00 00
2000000000000000 00 00
2000000000000000 FE 00
"""

STAGE_MUSIC = """
HellProminenceGalaxy scenario 0 MBGM_GALAXY_02
OceanRingGalaxy scenario 0 MBGM_GALAXY_03
OceanFloaterLandGalaxy scenario 0 MBGM_GALAXY_04
EggStarGalaxy scenario 0 MBGM_GALAXY_01
PhantomGalaxy scenario 0 MBGM_GALAXY_INTER
AstroDome scenario 1 MBGM_ASTRO_DOME
AstroDome scenario 2 MBGM_ASTRO_DOME
AstroDome scenario 3 MBGM_ASTRO_DOME
AstroDome scenario 4 MBGM_ASTRO_DOME
AstroDome scenario 5 MBGM_ASTRO_DOME
AstroDome scenario 6 MBGM_ASTRO_DOME_LOFT
HeavenlyBeachGalaxy scenario 0 MBGM_GALAXY_03
AstroGalaxy scenario 1 STM_ASTRO_OUT
AstroGalaxy scenario 2 STM_ASTRO_OUT_2
AstroGalaxy scenario 3 STM_ASTRO_OUT_3
AstroGalaxy scenario 4 MBGM_GALAXY_24
AstroGalaxy scenario 5 STM_ASTRO_OUT_3
AstroGalaxy scenario 6 STM_ASTRO_OUT_3
CosmosGardenGalaxy scenario 0 MBGM_GALAXY_14
HoneyBeeKingdomGalaxy scenario 1 MBGM_GALAXY_10
HoneyBeeKingdomGalaxy scenario 2 MBGM_GALAXY_10
HoneyBeeKingdomGalaxy scenario 3 MBGM_GALAXY_10_HURRY
HoneyBeeKingdomGalaxy scenario 4 MBGM_GALAXY_10
HoneyBeeKingdomGalaxy scenario 5 MBGM_GALAXY_10
HoneyBeeKingdomGalaxy scenario 6 MBGM_GALAXY_10
BeltConveyerExGalaxy scenario 0 MBGM_GALAXY_17
KoopaBattleVs1Galaxy scenario 0 MBGM_GALAXY_15
SurfingLv1Galaxy scenario 0 MBGM_GALAXY_03
SurfingLv2Galaxy scenario 0 MBGM_GALAXY_03
CubeBubbleExLv1Galaxy scenario 0 MBGM_GALAXY_12
CubeBubbleExLv2Galaxy scenario 0 MBGM_GALAXY_12
FlipPanelExGalaxy scenario 0 MBGM_GALAXY_13
TamakoroExLv1Galaxy scenario 0 MBGM_GALAXY_17
TamakoroExLv2Galaxy scenario 0 MBGM_GALAXY_17
BreakDownPlanetGalaxy scenario 0 MBGM_GALAXY_13
SandClockGalaxy scenario 0 MBGM_GALAXY_19
KoopaBattleVs2Galaxy scenario 0 MBGM_GALAXY_15
KoopaJrShipLv1Galaxy scenario 0 MBGM_GALAXY_09
HoneyBeeExGalaxy scenario 0 MBGM_GALAXY_17
TriLegLv1Galaxy scenario 0 MBGM_GALAXY_01_TOMB
TriLegLv2Galaxy scenario 0 MBGM_GALAXY_01_TOMB
CocoonExGalaxy scenario 0 MBGM_GALAXY_12
ReverseKingdomGalaxy scenario 0 MBGM_GALAXY_10
DarkRoomGalaxy scenario 0 MBGM_GALAXY_12
FactoryGalaxy scenario 0 MBGM_GALAXY_22
SkullSharkGalaxy scenario 0 MBGM_GALAXY_23
KoopaJrDriverGalaxy scenario 0 MBGM_GALAXY_01_TOMB
FloaterOtaKingGalaxy scenario 0 MBGM_GALAXY_01_TOMB
TransformationExGalaxy scenario 0 MBGM_GALAXY_13
LibraryRoom scenario 0 MBGM_LIBRARY
TearDropGalaxy scenario 0 MBGM_GALAXY_23
SnowCapsuleGalaxy scenario 0 MBGM_GALAXY_27
FishTunnelGalaxy scenario 0 MBGM_GALAXY_05
HeavensDoorGalaxy scenario 2 MBGM_GALAXY_24
HeavensDoorGalaxy scenario 3 MBGM_GALAXY_24
HeavensDoorGalaxy scenario 4 MBGM_GALAXY_24
HeavensDoorGalaxy scenario 5 MBGM_GALAXY_24
HeavensDoorGalaxy scenario 6 MBGM_GALAXY_24
TeresaMario2DGalaxy scenario 0 MBGM_GALAXY_12
OceanPhantomCaveGalaxy scenario 0 MBGM_GALAXY_INTER
KoopaBattleVs3Galaxy scenario 0 MBGM_GALAXY_28
PeachCastleGardenGalaxy scenario 0 STM_PROLOGUE_05
BattleShipGalaxy scenario 5 MBGM_GALAXY_21
CannonFleetGalaxy scenario 5 MBGM_GALAXY_21
PeachCastleFinalGalaxy scenario 0 STM_PROLOGUE_02
E3HeavenlyBeachGalaxy scenario 0 MBGM_GALAXY_13
OceanRingGalaxy change 1 MBGM_GALAXY_03
OceanRingGalaxy change 2 MBGM_GALAXY_18
OceanRingGalaxy change 3 MBGM_GALAXY_01_TOMB
OceanPhantomCaveGalaxy change 0 MBGM_GALAXY_12 state 0
OceanPhantomCaveGalaxy change 1 MBGM_GALAXY_05 state 1
OceanPhantomCaveGalaxy change 2 MBGM_GALAXY_INTER
OceanPhantomCaveGalaxy change 3 MBGM_GALAXY_06
OceanPhantomCaveGalaxy change 4 MBGM_GALAXY_18
EggStarGalaxy change 0 MBGM_GALAXY_12 state 0
EggStarGalaxy change 1 MBGM_GALAXY_01 state 1
EggStarGalaxy change 2 MBGM_GALAXY_INTER
EggStarGalaxy change 3 MBGM_GALAXY_01_TOMB
EggStarGalaxy change 4 MBGM_GALAXY_18
StarDustGalaxy change 0 MBGM_GALAXY_09 state 0
StarDustGalaxy change 1 MBGM_GALAXY_08 state 1
StarDustGalaxy change 2 MBGM_GALAXY_01_TOMB
StarDustGalaxy change 3 MBGM_GALAXY_12
StarDustGalaxy change 4 MBGM_GALAXY_13
StarDustGalaxy change 5 MBGM_KINOPIO_TANKEN
PhantomGalaxy change 0 MBGM_GALAXY_INTER state 0
PhantomGalaxy change 1 MBGM_GALAXY_06 state 1
PhantomGalaxy change 2 MBGM_GALAXY_12
PhantomGalaxy change 3 MBGM_GALAXY_18
BattleShipGalaxy change 0 MBGM_GALAXY_11 state 0
BattleShipGalaxy change 1 MBGM_GALAXY_13 state 1
BattleShipGalaxy change 2 MBGM_GALAXY_01_TOMB state 7
BattleShipGalaxy change 3 MBGM_GALAXY_18
HeavenlyBeachGalaxy change 0 MBGM_GALAXY_03
HeavenlyBeachGalaxy change 1 MBGM_GALAXY_13
HeavenlyBeachGalaxy change 2 MBGM_GALAXY_18
HeavenlyBeachGalaxy change 3 MBGM_GALAXY_17
IceVolcanoGalaxy change 0 MBGM_GALAXY_INTER state 0
IceVolcanoGalaxy change 1 MBGM_GALAXY_16 state 1
IceVolcanoGalaxy change 2 MBGM_GALAXY_13 state 2
IceVolcanoGalaxy change 3 MBGM_GALAXY_18
CannonFleetGalaxy change 0 MBGM_GALAXY_11 state 0
CannonFleetGalaxy change 1 MBGM_GALAXY_13 state 1
CannonFleetGalaxy change 2 MBGM_GALAXY_01_TOMB state 7
CannonFleetGalaxy change 3 MBGM_GALAXY_18
FactoryGalaxy change 0 MBGM_GALAXY_22 state 0
FactoryGalaxy change 1 MBGM_GALAXY_18 state 1
FactoryGalaxy change 2 MBGM_BOSS_MECHA_KOOPA state 2
FactoryGalaxy change 3 MBGM_GALAXY_27
FactoryGalaxy change 4 MBGM_BOSS_05_A
SandClockGalaxy change 0 MBGM_GALAXY_19
SandClockGalaxy change 1 MBGM_GALAXY_13
SandClockGalaxy change 2 MBGM_GALAXY_18
HeavensDoorGalaxy change 0 MBGM_GALAXY_24
HeavensDoorGalaxy change 1 MBGM_GALAXY_25
HeavensDoorGalaxy change 2 MBGM_GALAXY_26
HeavensDoorGalaxy change 3 MBGM_GALAXY_18
HoneyBeeKingdomGalaxy change 0 MBGM_GALAXY_10
HoneyBeeKingdomGalaxy change 1 MBGM_GALAXY_18
HoneyBeeKingdomGalaxy change 2 MBGM_GALAXY_10_HURRY
ReverseKingdomGalaxy change 0 MBGM_GALAXY_10
ReverseKingdomGalaxy change 1 MBGM_GALAXY_18
ReverseKingdomGalaxy change 2 MBGM_GALAXY_INTER
ReverseKingdomGalaxy change 3 MBGM_BOSS_05_A
CosmosGardenGalaxy change 0 MBGM_GALAXY_14
CosmosGardenGalaxy change 1 MBGM_GALAXY_13
CosmosGardenGalaxy change 2 MBGM_GALAXY_12
CosmosGardenGalaxy change 3 MBGM_GALAXY_18
HellProminenceGalaxy change 0 MBGM_GALAXY_02
HellProminenceGalaxy change 1 MBGM_GALAXY_18
KoopaBattleVs3Galaxy change 0 MBGM_GALAXY_28
SurfingLv1Galaxy change 0 MBGM_GALAXY_03
SurfingLv2Galaxy change 0 MBGM_GALAXY_03
"""
