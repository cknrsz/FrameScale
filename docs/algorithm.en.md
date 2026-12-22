# How Frame Reuse Works in FrameScale

Many anime episodes, visual novels, dialogue presentations, and screen recordings contain large numbers of **frames that appear completely static or repeated to the human eye**. Running AI super-resolution on every single frame wastes both time and electricity.

FrameScale's **Frame Reuse** feature pre-screens frames for your GPU before upscaling: only frames with real visual changes are sent to the AI upscaler, while frames that are virtually identical to the preceding one simply **copy the already upscaled result**.

> **Tip**: Frame reuse is **not frame dropping**. The output video keeps the exact same frame rate, total frame count, and duration as the source—it simply avoids redundant computation on repeated frames.

---

## 1. Why Can't We Just Check If Two Frames Are Identical?

If you compare raw pixel data between two frames directly, you will find that even when a scene looks completely still, the underlying data is rarely identical.

This happens because most videos (such as MP4 / H.264) use lossy compression, which inevitably introduces subtle **compression noise**. Even when two adjacent frames depict the exact same still scene, every pixel's brightness and color fluctuate slightly.

Therefore, frame reuse comes down to one core challenge: **how to accurately distinguish "compression noise" from "real visual changes."**

---

## 2. How Does FrameScale Measure the Difference Between Two Frames?

To avoid being fooled by noise while still catching small movements like a character blinking, lip movement, or a subtitle popping up, FrameScale uses an **"Adaptive Grid Partitioning + Local Maximum Difference"** method:

<p align="center">
  <img src="./images/algorithm_grid_en.svg" width="800" alt="Adaptive Grid Partitioning and Local Difference Measurement Diagram" />
</p>

It works in three steps:

1. **Divide the frame into a fine grid of cells**  
   Based on the video resolution, FrameScale automatically splits each frame into many uniform small blocks (for example, a 1080p video is divided into a grid of several dozen by several dozen cells).
2. **Average within each cell to cancel out random noise**  
   Inside each cell, the software computes the average luminance and chrominance. Because compression noise fluctuates randomly in both positive and negative directions, averaging within a cell cancels most of it out—whereas real visual changes are coherent and remain intact.  
   At the same time, FrameScale records the "center-of-mass shift" of brightness inside each cell (first-order spatial moments) so that very thin lines shifting slightly within a cell aren't hidden by simple averaging.
3. **Capture only the cell with the largest change**  
   When comparing two adjacent frames, FrameScale does **not** average differences across the entire image. Instead, it picks the **single cell with the most noticeable change** and converts it into an intuitive **difference score** (minimum `0`; higher values mean greater visual change).  
   The benefit is clear: even if 99% of the background is completely motionless, a single eye blink or a new character appearing in the corner immediately spikes that local cell's score, without being diluted by the static background.

---

## 3. Two Core Parameters: Tolerance and Neighbor Factor

Once FrameScale obtains the difference scores between each frame and its neighbors, it uses two parameters to decide whether a frame should be **upscaled** or **reused**:

<p align="center">
  <img src="./images/algorithm_decision_en.svg" width="800" alt="Tolerance and Neighbor Factor Decision Logic Diagram" />
</p>

### 1. Tolerance (Main Threshold $S$, range `0–100`, default `30`)

**Tolerance** is the main threshold for deciding whether the current frame differs from the previous frame:

- **Rule**: Whenever the difference score against the previous frame is **$\ge S$**, the frame is marked to **Upscale**.
- **Higher Tolerance**: More tolerant of compression noise, yielding a higher reuse rate and faster upscaling, though setting it too high may miss subtle visual details.
- **Lower Tolerance**: Stricter and more faithful to subtle changes, but may misclassify static noise as needing upscaling.
- **Set to `0`**: Strictest mode—**only frames with completely identical raw data** are reused; even the tiniest difference triggers upscaling.

### 2. Neighbor Factor ($k$, range `0.10–1.00`, default `0.50`)

Looking only at the difference against the previous frame has an inherent limitation: **slow camera pans/zooms or gradual brightness fades**.

In slowly changing scenes, the per-frame difference from the previous frame is small (for example, steady around `20`, below the default Tolerance of `30`). Relying solely on the main threshold would misclassify the entire slow motion as "static" and freeze the image. Yet lowering Tolerance to `15` just to catch slow motion would let compression noise from static scenes slip through everywhere else.

**Neighbor Factor** serves as a second line of defense designed specifically to resolve this trade-off:

- **Rule**: In addition to checking the difference vs. the previous frame, FrameScale also checks the difference vs. the next frame. If the **smaller** of those two differences reaches **$k \times S$** (e.g., $0.50 \times 30 = 15$ by default), it indicates continuous motion across consecutive frames, and the frame is also marked to **Upscale**.
- **Why is this so effective?**
  - **Catches continuous slow motion**: During slow motion, both backward and forward differences stay steady, so both easily exceed $k \times S$ and the entire sequence is upscaled smoothly.
  - **Spares anime "on twos / on threes"**: Many anime scenes only change artwork every 2 or 3 frames (e.g., `A A B B C C`). For the repeated frame `A`, its difference from the previous frame is near `0`, so the minimum of the two adjacent differences is also `0`—never triggering a false upscale.
  - **Filters isolated noise spikes**: An occasional brightness blip in a static shot rarely pushes both adjacent differences above $k \times S$ simultaneously, greatly reducing false positives.
- **Set to `1.00`**: Makes $k \times S = S$, effectively disabling neighbor slow-motion detection and relying solely on the main threshold.

---

## 4. Complete Decision Rules at a Glance

For a video with $N$ frames, the decision logic for each frame is straightforward:

1. **Frame 1 (First frame)**: Always **Upscale** (serves as the baseline for subsequent frames).
2. **Byte-identical frames**: If the current frame's raw data bytes are identical to the previous frame's, immediately **Reuse** and skip further computation.
3. **All other middle frames**: **Upscale** if **either** condition below is met; otherwise **Reuse** the most recently upscaled frame:
   - $\text{Diff score vs. previous frame} \ge S$
   - $\min(\text{Diff score vs. previous frame},\; \text{Diff score vs. next frame}) \ge k \times S$
4. **Last frame**: Since there is no next frame, to avoid missing continuous slow motion on the final frame, it checks only $\text{Diff score vs. previous frame} \ge k \times S$.

---

## 5. Practical Tuning Tips

In most cases, the default **Tolerance `30` + Neighbor Factor `0.50`** provides a great balance. If you want to fine-tune for specific footage, consider these guidelines:

| Footage Type | Recommended Direction | Rationale |
| :--- | :--- | :--- |
| **Clean anime / visual novels / screen recordings** | Keep defaults (`30 / 0.50`), or slightly lower Tolerance (`20–25`) | Very low noise floor; even a lower Tolerance achieves high reuse while preserving maximum fidelity. |
| **Noisy older footage / low-bitrate compressed video** | Raise Tolerance (`35–50`), keep Neighbor Factor at `0.50–0.65` | Compression noise raises the baseline difference score on static frames; relaxing Tolerance avoids wasted compute. |
| **Frequent very slow pans / dark fade-ins & fade-outs** | Lower Neighbor Factor (`0.30–0.45`) | Increases sensitivity to continuous subtle motion, preventing stutter or frozen frames during slow transitions. |
| **Static slides / presentations with minimal motion** | Raise Neighbor Factor to `0.80–1.00` | Slow-motion protection is rarely needed; weakening or disabling neighbor checks further reduces noise-triggered upscales. |

> **Pro Tip**: In the **Frame Review Workbench**, dragging the **Tolerance** or **Neighbor Factor** sliders on the right updates the difference curve and reuse rate at the bottom **in real time**. Observe the noise floor height during static segments and place the threshold line just above the noise floor and below real-motion spikes to quickly find the ideal parameters for your video.
