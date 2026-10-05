"""Ablation profiles for the C3 experiment (批次 6.1).

The claim this project makes is that the **harness** is the value, not the model.
That claim is untestable by running the product once — you have to vary the
harness and hold the model fixed.  These profiles are that variation.

Each step adds exactly one **layer**, so a difference between two adjacent
profiles is attributable to that layer:

====================  ======  ========  =======  =====  ===========================
profile               规范     合同       Sensor   循环    与上一步的差
====================  ======  ========  =======  =====  ===========================
``bare``              —        —         —        —      （基线：给工具，自己干）
``guides``            ✓        ✓         —        —      + **Guide 层**：CONVENTIONS + 合同
``full``              ✓        ✓         ✓        ✓      + **验证层**：Sensor + 反馈循环
====================  ======  ========  =======  =====  ===========================

每一层由两个开关组成，这是有意的：

* Guide 层的"规范"与"合同"拆不开 —— 合同是规范的可执行形式。
* 验证层的"Sensor"与"循环"拆不开 —— 没有证据就重试正是缺陷 14 的盲重试死循环，
  单独做一个"有循环无 Sensor"的 arm 只会重演那个失败模式。

Two things are deliberately **not** measured by the Evaluator's own verdict:

* the verdict itself — it is produced by the thing under test, so using it as
  the outcome measure would be circular;
* anything requiring a human judge.

The outcome measures in :mod:`src.harness.ablation.measure` are objective:
does the produced codebase's own test suite pass, is the requested feature
actually present, are the project's conventions respected, and what did it cost.

A note on fairness: ``bare`` still gets the tool set.  Removing the tools too
would confound "no constraints" with "no way to look at the code", and would
measure something nobody claims.  The ablation isolates the **constraint
system**, which is precisely what the project argues is the value.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class AblationProfile:
    """One point in the ablation space."""

    name: str
    label: str
    #: Inject ``CONVENTIONS.md`` into the agents' prompts.
    guides: bool
    #: Run the Planner, i.e. give the Generator an acceptance contract.
    planner: bool
    #: Evaluator runs the computational sensors (independent tests + lint).
    sensors: bool
    #: Allow retries and replanning after a failed evaluation.
    loop: bool

    def describes(self) -> str:
        return (
            f"guides={self.guides}, planner={self.planner}, "
            f"sensors={self.sensors}, loop={self.loop}"
        )


#: The three arms of the experiment, in increasing order of harness capability.
PROFILES: tuple[AblationProfile, ...] = (
    AblationProfile(
        name="bare",
        label="裸 LLM：给工具，自己干",
        guides=False,
        planner=False,
        sensors=False,
        loop=False,
    ),
    AblationProfile(
        name="guides",
        label="有 Guides 无 Sensors：加规范与合同，但不独立验证",
        guides=True,
        planner=True,
        sensors=False,
        loop=False,
    ),
    AblationProfile(
        name="full",
        label="完整 PGE：规范 + 合同 + 独立 Sensor + 反馈循环",
        guides=True,
        planner=True,
        sensors=True,
        loop=True,
    ),
)

#: The production default — the harness exactly as it ships.
FULL = PROFILES[-1]

_PROFILES_BY_NAME = {profile.name: profile for profile in PROFILES}


def resolve_profile(name: str | None) -> AblationProfile:
    """Look up a profile by name.  Unknown or ``None`` means the full harness.

    Passing an unknown name must not silently degrade a run into a different
    arm of the experiment, so it raises.
    """
    if name is None:
        return FULL
    try:
        return _PROFILES_BY_NAME[name]
    except KeyError:
        raise ValueError(
            f"Unknown ablation profile {name!r}. Known profiles: {sorted(_PROFILES_BY_NAME)}"
        ) from None
