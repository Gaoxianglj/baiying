from __future__ import annotations

import json

from companion.skills.base import Skill, SkillError, SkillResult


class Trpg(Skill):
    name, label = "trpg", "跑团系统"
    markers = {
        "团务": "【团务：操作 JSON】查询/管理当前团、角色、正式检定。状态/角色/检定列表/额度无需模型代算。"
        "不能直接改骰点；旁观者不能推进剧情；KP秘密只在私聊。",
        "查团规": "【查团规：关键词】只从本团当前权限可见的已索引资料取相关片段，返回源页与版本，不整本读取。",
    }

    def __init__(self, controller):
        self.controller = controller
        self.markers = {
            **self.markers,
            "筹备团": (
                "【筹备团：JSON】建团/绑卡/关联资料/检查草案（由本团KP执行，保留旧档）。"
                "action=准备可传 name、rules、template、module、characters=[{person,path/card}]、"
                "scene/scenes+start_scene、start=true、campaign；"
                "action=绑定角色传 campaign/person/path；action=关联资料传 campaign/path/role；"
                "action=检查传 campaign。person 省略或填 self 为本人，他人填 QQ 号；card 须含八属性与真实 skills/items，不得猜测数值。"
            ),
        }

    def enabled(self):
        return self.controller.config.trpg.enabled

    def allowed(self, ctx):
        return ctx.body != "qq" or ctx.private or ctx.trpg_mentioned or bool(self.controller.active(ctx))

    def run(self, marker, arg, ctx):
        if not self.allowed(ctx):
            raise SkillError("当前群未开团，筹备或开启请先 @白璎")
        if not self.enabled():
            raise SkillError("跑团功能已关闭")
        if marker == "筹备团":
            try:
                args = json.loads(arg)
            except ValueError as error:
                raise SkillError("筹备参数需要合法JSON对象") from error
            result = self.controller.setup.run(ctx, args)
            return SkillResult(result["text"], max_chars=12000)
        line = ("检索 " + arg) if marker == "查团规" else arg
        _, args = self.controller.parse(line)
        if args.get("private"):
            raise SkillError("KP全文只走专用私聊指令或控制台，不放进普通聊天模型上下文")
        result = self.controller.command(ctx, line)
        return SkillResult(result["text"], files=result.get("files", []), max_chars=16000)

    def context(self, ctx):
        if self.controller.store.path.exists():
            try:
                current = self.controller.service.campaign(ctx)
            except SkillError:
                current = None
            if current and self.controller.host.enabled(current):
                return (
                    f"白璎是本团{current['id']}的AI主持，当前{current['status']}。"
                    "玩家说继续跑团、确认继续、暂停、查看状态由程序专用主持通道处理。"
                    "普通聊天工具仍以当前用户身份执行，不冒充KP；KP原文不进入普通聊天。"
                )
        campaign = self.controller.active(ctx)
        if not campaign:
            joined = []
            if ctx.private and self.controller.store.path.exists():
                for row in self.controller.store.listing():
                    try:
                        own = self.controller.service.campaign(ctx, row["id"])
                        joined.append(
                            {"id": own["id"], "name": own["name"], "status": own["status"]}
                        )
                    except SkillError:
                        pass
            if not joined:
                return ""
            return "正式团状态以程序记录为准。你可查询此人参与的团：" + str(joined[:5])
        return (
            f"本聊天有活跃团{campaign['id']}，当前状态版本{campaign['version']}。"
            "只有登记玩家能行动；先说目标/成功率/失败风险，禁止用猜测改卡、重投或泄露KP资料。"
        )

    def status(self):
        return "独立存档、程序裁定、角色权限、按页资料及模型预算"
