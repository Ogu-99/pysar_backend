# Code sources

This is a listing of the sources used during development to implement the native code in Pysar 2's `native` module.
Pysar 2's native lib is based off Pysar 1's core library + the now mentioned sources. 
I tried t make it as granular as possible so that anyone could just build this together themselves.
So thanks to all of these projects for their hard work! 

This is WIP, so I might have forgotten some things to mentions. This will get updated regularily.

---

## Opus library

The Opus library was directly taken from [libopus 1.6.1][opus] and mentioned in Pysar's licenses.

## DSP-Adpcm 

`DSPCorrelateCoefs()` ported from [`grok.c`][grok-coefs] and `DSPEncodeFrame()` is also ported from
[`grok.c`][grok-frame]. Generally speaking, this is the base of the whole DSP-ADPCM implementation.

The decoding is from Dolphin's [`DSPAccelerator.cpp`][dolphin-accel] and vgmstream's [`ngc_dsp_decoder.c`][vgm-dsp].

## IMA-DSP-Adpcm Decoder

Information was taken from [GBATEK's "DS Sound Notes"][gbatek-sound]

## Programmable Sound Generator (PSG)

Also taken from [GBATEK's "DS Sound Notes"][gbatek-sound]

## Source tables (`render/src_tables.h`)
Is taken from [TuneBloom's `VoiceImpl.cpp`][tb-src].

## AFC Decoding

The decoding is from Dolphin's ([`Zelda.cpp`][dolphin-zelda]) with the coefficients of `JASDsp::DSPADPCM_FILTER` from
the Twilight Princess decomp ([`JASDSPInterface.cpp`][tp-afc]) + vgmstream's [`afc_decoder.c`][vgm-afc].

## Compression
LZ10 from [GBATEK's "BIOS Decompression Functions"][gbatek-lz] and LZ11 from [DSDecmp][dsdecmp-lz11].

Yaz0 information is from [ZeldaMods wiki][yaz0].

---

# Audio Rendering

This is the most interesting part for most I guess. General source before reading the granular 
listing, are the Skyword Sword decomp, Dolphin, the NW4C decomp and Wii Sports.

## General

The DSP's ramps of volume and mixing are from Dolphin's HLE of AX ([`AXVoice.h`][dolphin-mix]).

## Wii

`render/render.c` and `render/render_tracks.c` are from the Skyward Sword decompilation: [`snd_Channel.cpp`][ss-channel], 
[`snd_AxVoice.cpp`][ss-axvoice], [`snd_SeqTrack.cpp`][ss-seqtrack] and [`snd_MmlParser.cpp`][ss-mml]. 

`render/envelope.c` is from [`snd_EnvGenerator.cpp`][ss-env].

`render/lfo.c` is from  [`snd_Lfo.cpp`][ss-lfo].

`render/low_pass.c`is from `CalcLpfFreqTable` ([`snd_Util.cpp`][ss-lpf]). The coefficients are those of AX's `AXGetLpfCoefs()`
in the Wii Sports decompilation ([`AXVPB.c`][ogws-lpf]) and the filter is from ([`AXVoice.h`][dolphin-lpf]). 

`render/biquad.c` and `render/biquad_tables.h` from Skyward Sword ([`snd_BiquadFilterPreset.cpp`][ss-biquad]).

`render/ratios.c` contains tables found in ([`snd_Util.cpp`][ss-util]).


## 3DS
From the NW4C decomp [`snd_Channel.cpp`][ctr-channel]. 

The 3DS' envelope is from [`snd_CurveAdshr.cpp`][ctr-adshr].

The 3DS' LFO is from [`snd_CurveLfo.cpp`][ctr-lfo].

The 3DS' biquad is from ([`snd_BiquadFilterPresets.cpp`][ctr-biquad]). 

## Wii U

`render/voice_input.c` is from `src_tables.h`.

# JAudio

JAudio2's resampler follows Dolphin's [`Zelda.cpp`][dolphin-zelda], and there is much more...


| File                                                                               | Source                                                                                                                                                                                       |
|------------------------------------------------------------------------------------|----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| `jaudio/jaudio_tables.c`                                                           | From Super Mario Galaxy ([`JASOscillator.cpp`][petari-osc]) and Twilight Princess ([`JASDSPInterface.cpp`][tp-dsp])                                                                          |
| `jaudio/table_envelope.c`                                                          | `JASOscillator` in the Super Mario Galaxy decompilation ([`JASOscillator.cpp`][petari-osc]).                                                                                                 |
| `jaudio/jaudio_voice.c`                                                            | `JASChannel` in the same ([`JASChannel.cpp`][petari-channel]), and the DSP's side as Dolphin's [`Zelda.cpp`][dolphin-zelda] does it.                                                         |
| `jaudio/jaudio1_tables.c`                                                          | The literals of `tables.c` and `centcalc.c` in the Pikmin decompilation ([`src/jaudio/`][pikmin-jaudio]).                                                                                    |
| `jaudio/jaudio1_voice.c`, `jaudio/jaudio1_oscillator.c`, `render/render_jaudio1.c` | From the Pikmin decomp ([`src/jaudio/`][pikmin-jaudio]).                                                                                                                                     |
| `jaiseq/`, `sequence/jai_clock.c`                                                  | From JAudio2 from Super Mario Galaxy ([`JAudio2/`][petari-jaudio2]) and Twilight Princess. And JAudio1 from Pikmin ([`src/jaudio/`][pikmin-jaudio]) and Wind Waker ([`JAudio/`][tww-jaudio]) |

## Licenses

### gc-dspadpcm-encode

```
The MIT License (MIT)

Copyright (c) 2015 Jack Andersen

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

### TuneBloom

```
MIT License

Copyright (c) 2026 STUPID Modder

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

libopus's license is `third_party/opus/COPYING`.

[opus]: https://downloads.xiph.org/releases/opus/opus-1.6.1.tar.gz
[grok-coefs]: https://github.com/jackoalan/gc-dspadpcm-encode/blob/039712baa1291fbd77a1390e0496757122efd81b/grok.c#L293
[grok-frame]: https://github.com/jackoalan/gc-dspadpcm-encode/blob/039712baa1291fbd77a1390e0496757122efd81b/grok.c#L412
[tb-src]: https://github.com/stupidestmodder/TuneBloom/blob/6f90afd832d92825c95d9b2b7570117211580b87/TuneBloom/src/snd-ply/VoiceImpl.cpp#L138
[ss-biquad]: https://github.com/zeldaret/ss/blob/96f2dd5497c4ceb595de76fd897fbb1542b27323/src/nw4r/snd/snd_BiquadFilterPreset.cpp
[ss-biquad-pick]: https://github.com/zeldaret/ss/blob/96f2dd5497c4ceb595de76fd897fbb1542b27323/src/nw4r/snd/snd_BiquadFilterPreset.cpp#L576
[ss-channel]: https://github.com/zeldaret/ss/blob/96f2dd5497c4ceb595de76fd897fbb1542b27323/src/nw4r/snd/snd_Channel.cpp
[ss-axvoice]: https://github.com/zeldaret/ss/blob/96f2dd5497c4ceb595de76fd897fbb1542b27323/src/nw4r/snd/snd_AxVoice.cpp
[ss-seqtrack]: https://github.com/zeldaret/ss/blob/96f2dd5497c4ceb595de76fd897fbb1542b27323/src/nw4r/snd/snd_SeqTrack.cpp
[ss-mml]: https://github.com/zeldaret/ss/blob/96f2dd5497c4ceb595de76fd897fbb1542b27323/src/nw4r/snd/snd_MmlParser.cpp
[ss-env]: https://github.com/zeldaret/ss/blob/96f2dd5497c4ceb595de76fd897fbb1542b27323/src/nw4r/snd/snd_EnvGenerator.cpp#L150
[ss-lfo]: https://github.com/zeldaret/ss/blob/96f2dd5497c4ceb595de76fd897fbb1542b27323/src/nw4r/snd/snd_Lfo.cpp
[ss-lpf]: https://github.com/zeldaret/ss/blob/96f2dd5497c4ceb595de76fd897fbb1542b27323/src/nw4r/snd/snd_Util.cpp#L591
[ss-util]: https://github.com/zeldaret/ss/blob/96f2dd5497c4ceb595de76fd897fbb1542b27323/src/nw4r/snd/snd_Util.cpp#L30
[ctr-biquad]: https://github.com/ctrdecomp/NintendoWare4Ctr/blob/15ddb5632db5a6f0d2f46e3827fc78df468684bd/sources/libraries/snd/snd_BiquadFilterPresets.cpp
[ctr-channel]: https://github.com/ctrdecomp/NintendoWare4Ctr/blob/15ddb5632db5a6f0d2f46e3827fc78df468684bd/sources/libraries/snd/snd_Channel.cpp
[ctr-adshr]: https://github.com/ctrdecomp/NintendoWare4Ctr/blob/15ddb5632db5a6f0d2f46e3827fc78df468684bd/sources/libraries/snd/snd_CurveAdshr.cpp
[ctr-lfo]: https://github.com/ctrdecomp/NintendoWare4Ctr/blob/15ddb5632db5a6f0d2f46e3827fc78df468684bd/sources/libraries/snd/snd_CurveLfo.cpp
[ogws-lpf]: https://github.com/doldecomp/ogws/blob/e5a4d369011062fe243aa63f6c2e2853854c395d/src/revolution/AX/AXVPB.c#L508
[dolphin-zelda]: https://github.com/dolphin-emu/dolphin/blob/3eb30c7620b4475b2e0404228ba0d2b238a132f1/Source/Core/Core/HW/DSPHLE/UCodes/Zelda.cpp
[dolphin-accel]: https://github.com/dolphin-emu/dolphin/blob/3eb30c7620b4475b2e0404228ba0d2b238a132f1/Source/Core/Core/DSP/DSPAccelerator.cpp
[dolphin-mix]: https://github.com/dolphin-emu/dolphin/blob/3eb30c7620b4475b2e0404228ba0d2b238a132f1/Source/Core/Core/HW/DSPHLE/UCodes/AXVoice.h#L363
[dolphin-lpf]: https://github.com/dolphin-emu/dolphin/blob/3eb30c7620b4475b2e0404228ba0d2b238a132f1/Source/Core/Core/HW/DSPHLE/UCodes/AXVoice.h#L389
[dolphin-biquad]: https://github.com/dolphin-emu/dolphin/blob/3eb30c7620b4475b2e0404228ba0d2b238a132f1/Source/Core/Core/HW/DSPHLE/UCodes/AXVoice.h#L396
[vgm-afc]: https://github.com/vgmstream/vgmstream/blob/d9875b1fff307e4759dfb85e49e3d5e6fb196f7c/src/coding/afc_decoder.c
[vgm-dsp]: https://github.com/vgmstream/vgmstream/blob/d9875b1fff307e4759dfb85e49e3d5e6fb196f7c/src/coding/ngc_dsp_decoder.c
[tp-afc]: https://github.com/zeldaret/tp/blob/c8fa8c9e2aab72cf4e5db0e5d1c84a9ea6ee6eb0/libs/JSystem/src/JAudio2/JASDSPInterface.cpp#L98-L103
[tp-dsp]: https://github.com/zeldaret/tp/blob/c8fa8c9e2aab72cf4e5db0e5d1c84a9ea6ee6eb0/libs/JSystem/src/JAudio2/JASDSPInterface.cpp
[petari-osc]: https://github.com/SMGCommunity/Petari/blob/74207e2b30265123a3523ea831b4736508bda2e8/src/JSystem/JAudio2/JASOscillator.cpp
[petari-channel]: https://github.com/SMGCommunity/Petari/blob/74207e2b30265123a3523ea831b4736508bda2e8/src/JSystem/JAudio2/JASChannel.cpp
[petari-jaudio2]: https://github.com/SMGCommunity/Petari/tree/74207e2b30265123a3523ea831b4736508bda2e8/src/JSystem/JAudio2
[pikmin-jaudio]: https://github.com/projectPiki/pikmin/tree/9a2163626a269ae7c699fc195cf91a5ca791044d/src/jaudio
[tww-jaudio]: https://github.com/zeldaret/tww/tree/729d48a1c2c4bd09d54b75163788946a22f501ca/src/JSystem/JAudio
[gbatek-sound]: https://problemkaputt.de/gbatek.htm#dssoundnotes
[gbatek-lz]: https://problemkaputt.de/gbatek.htm#biosdecompressionfunctions
[dsdecmp-lz11]: https://github.com/Barubary/dsdecmp/blob/089c2b03109ea5c99568dd3109edc497cdcea492/CSharp/DSDecmp/Formats/Nitro/LZ11.cs
[yaz0]: https://zeldamods.org/wiki/Yaz0
