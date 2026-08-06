# Audio Prompt Patterns

## Music Template

```text
A [genre/subgenre] track at exactly [BPM] BPM in [meter], in [key and mode], using [harmonic language or chord progression]. [Drums/rhythm] establish [groove, subdivision, swing, or syncopation]. [Lead instruments and register] perform [musical behavior] while [supporting instruments and roles] provide [function]. Structure the arrangement as [bar-based sections or duration-compatible timeline]. [Performance, articulation, dynamics, and energy curve]. [Production era/style], [stereo placement], [frequency balance], [mix character], and [mastering intent].
```

Example:

```text
A polished electronic funk instrumental at exactly 112 BPM in 4/4, centered on E Dorian with a repeating Em7–A7 vamp. Tight sixteenth-note drums use light swing and syncopated ghost notes; a warm elastic bass locks to the kick. Muted rhythm guitar and bright analog synth stabs support a concise mid-register lead. Use an 8-bar drum-and-bass intro, a 16-bar main groove, an 8-bar expanded hook, then a 4-bar breakdown and resolved final hit. Energetic human timing, short articulated notes, gradual lift from mezzo-forte to forte, wide stereo image, centered kick and bass, controlled sub frequencies, crisp transients, clean modern studio mix, balanced master with no vocals.
```

## Professional Music Checklist

Choose coherent values rather than listing every possibility:

- Tempo: exact BPM; mention half-time or double-time feel separately.
- Meter: `4/4`, `3/4`, `6/8`, `7/8`, or another justified signature.
- Tonality: key plus major/minor/mode, or state atonal, chromatic, drone-based, or percussion-only.
- Harmony: chord progression, pedal tone, modal vamp, harmonic rhythm, or texture-based alternative.
- Rhythm: subdivision, swing percentage only when useful, syncopation, clave, shuffle, polyrhythm, or straight feel.
- Form: intro, verse, chorus, bridge, breakdown, outro; express in bars and keep it plausible for the requested duration.
- Performance: articulation, velocity, humanization, register, phrasing, dynamics, and energy curve.
- Production: recording era, sound design, stereo placement, depth, frequency balance, transient control, saturation, reverb, mix, and mastering intent.

When the user omits values, infer a musically coherent set and mark the inferred values in the Chinese explanation. Never claim the user supplied them.

## SFX Template

```text
A [size/material/object] [action] with [force/speed]. First [onset], then [main event], followed by [decay/secondary detail]. Recorded [distance/perspective] in [environment], with [spatial character]. Clean isolated [production use] sound effect, [dynamic/timbral qualities].
```

Example:

```text
A heavy wooden door slowly opens on dry rusted hinges. First a low strained creak rises in pitch, then the wood flexes with two short groans, followed by one deep solid slam and a brief room decay. Recorded three meters away in a stone corridor, natural early reflections, clean isolated cinematic sound effect, strong transient without clipping.
```

## Ambience Template

```text
[Location] at [time] during [weather]. In the foreground, [layer and motion]; farther away, [background layers]. Subtle natural variation over [duration], listener positioned [perspective]. [Recording style], [spatial image], no prominent one-off event.
```

## Timed Structure

Use approximate ranges only when sequence is essential:

```text
During the first 3 seconds, ... From 3 to 7 seconds, ... In the final 2 seconds, ...
```

Keep ranges non-overlapping and within the requested duration. Prefer three stages or fewer for clips under 15 seconds.

## Seamless Loop

State that the texture and energy should remain stable at both boundaries:

```text
A seamless looping ambience with no exposed attack, no final cadence, consistent room tone and energy at the beginning and end.
```

Do not request a dramatic ending in the same prompt.

## Transition or Riser

Describe the energy curve and endpoint:

```text
A ten-second cinematic riser beginning as a quiet low-frequency rumble, gradually adding metallic resonance and accelerating pulses, reaching one bright impact exactly at the end, clean trailer sound design.
```

## Diagnosing Poor Results

- Noise/static: simplify layers; name the dominant source first; remove excessive “gritty,” “harsh,” or “distorted” wording; add relevant clean-output negatives.
- Silence/weak event: specify a strong onset, force, proximity, and foreground dominance.
- Wrong event order: use `first`, `then`, and `followed by`, or no more than three timed stages.
- Muddy music: reduce simultaneous instruments; define bass/drum roles; request controlled low end and separation.
- Unwanted vocals: add `instrumental, no vocals` positively when appropriate and `unwanted speech, singing` negatively.
- Abrupt ending: request a natural decay or resolved final hit and add `abrupt cut` to negatives.

## Negative Prompt Guidance

Use 3–8 relevant defects. Typical options:

```text
white noise, static, clipping, digital distortion, unwanted speech, unwanted music, silence, abrupt cut, excessive reverb, muddy low end, harsh high frequencies, phasey stereo
```

Do not automatically include `reverb`, `noise`, or `distortion` when they are part of the requested sound.
