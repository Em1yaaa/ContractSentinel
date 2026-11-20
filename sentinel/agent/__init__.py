"""Agent 子包：共享大脑 / 决策策略 / 主循环 / 双端同步 / 技能（docs/18）。"""

from .brain import BrainInfo, SharedBrain
from .loop import AgentLoop, Activity
from .policy import DecisionPolicy, Finding, PolicyDecision
from .skills import Skill, SkillManager, parse_skill_md
from .sync import SyncCoordinator

__all__ = ["AgentLoop", "Activity", "BrainInfo", "DecisionPolicy", "Finding", "PolicyDecision",
           "SharedBrain", "Skill", "SkillManager", "SyncCoordinator", "parse_skill_md"]
