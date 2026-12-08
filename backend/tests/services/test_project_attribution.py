"""ProjectModel + project_attribution 解析层测试（ADR-0029 P1）。"""

import pytest
from sqlalchemy.exc import IntegrityError

from backend.models.project import TestProject
from backend.models.project_model import ProjectModel
from backend.services.project_attribution import (
    device_project_id_expr,
    resolve_project_id,
    resolve_rules,
)


@pytest.fixture
def _rule_project(db_session):
    project = TestProject(project_key="RULE-A", display_name="rule", source="USER")
    db_session.add(project)
    db_session.commit()
    return project


class TestResolveProjectId:
    def test_hit_returns_project_id(self, db_session, _rule_project):
        db_session.add(ProjectModel(
            project_id=_rule_project.id, match_value="MLD_LX2"))
        db_session.commit()
        assert resolve_project_id(db_session, "MLD_LX2") == _rule_project.id

    def test_no_rule_returns_none(self, db_session):
        assert resolve_project_id(db_session, "Z2581") is None

    def test_blank_model_returns_none(self, db_session, _rule_project):
        db_session.add(ProjectModel(
            project_id=_rule_project.id, match_value="MLD_LX2"))
        db_session.commit()
        assert resolve_project_id(db_session, None) is None
        assert resolve_project_id(db_session, "") is None

    def test_inactive_rule_not_matched(self, db_session, _rule_project):
        db_session.add(ProjectModel(
            project_id=_rule_project.id, match_value="MLD_LX2",
            is_active=False))
        db_session.commit()
        assert resolve_project_id(db_session, "MLD_LX2") is None

    def test_same_model_cannot_rule_to_two_projects(
        self, db_session, _rule_project
    ):
        """活跃唯一索引：同型号双归属直接 IntegrityError（DB 层保证）。"""
        other = TestProject(project_key="RULE-B", display_name="b", source="USER")
        db_session.add(other)
        db_session.commit()
        db_session.add(ProjectModel(
            project_id=_rule_project.id, match_value="MLD_LX2"))
        db_session.commit()
        with pytest.raises(IntegrityError):  # SQLite/PG 都报唯一冲突
            db_session.add(ProjectModel(
                project_id=other.id, match_value="MLD_LX2"))
            db_session.commit()
        db_session.rollback()


class TestProductPrecedence:
    """ADR-0029 v2.7：PRODUCT 规则优先、MODEL 回退。"""

    def _two_projects(self, db_session, _rule_project):
        other = TestProject(project_key="RULE-C", display_name="c", source="USER")
        db_session.add(other)
        db_session.commit()
        return other

    def test_product_hit_wins_over_model(self, db_session, _rule_project):
        other = self._two_projects(db_session, _rule_project)
        db_session.add_all([
            ProjectModel(project_id=_rule_project.id, match_value="MLD_LX3",
                         match_type="MODEL"),
            ProjectModel(project_id=other.id, match_value="MLD-LX3-Movi",
                         match_type="PRODUCT"),
        ])
        db_session.commit()
        assert resolve_project_id(
            db_session, "MLD_LX3", product="MLD-LX3-Movi") == other.id
        # 无 product 参数 = 现行行为，只看 MODEL 行
        assert resolve_project_id(db_session, "MLD_LX3") == _rule_project.id

    def test_product_miss_falls_back_to_model(self, db_session, _rule_project):
        db_session.add(ProjectModel(
            project_id=_rule_project.id, match_value="MLD_LX3",
            match_type="MODEL"))
        db_session.commit()
        assert resolve_project_id(
            db_session, "MLD_LX3", product="MLD-LX3-Entel") == _rule_project.id

    def test_null_product_falls_back(self, db_session, _rule_project):
        db_session.add(ProjectModel(
            project_id=_rule_project.id, match_value="MLD_LX3",
            match_type="MODEL"))
        db_session.commit()
        assert resolve_project_id(db_session, "MLD_LX3", product=None) == _rule_project.id
        assert resolve_project_id(db_session, "MLD_LX3", product="") == _rule_project.id

    def test_product_match_case_insensitive(self, db_session, _rule_project):
        other = self._two_projects(db_session, _rule_project)
        db_session.add(ProjectModel(
            project_id=other.id, match_value="MLD-LX3-Movi",
            match_type="PRODUCT"))
        db_session.commit()
        assert resolve_project_id(
            db_session, "MLD_LX3", product="mld-lx3-movi") == other.id

    def test_model_and_product_same_value_coexist(self, db_session, _rule_project):
        """v2.7 唯一索引按 (match_type, lower) 分键：同值跨类型合法共存。"""
        db_session.add_all([
            ProjectModel(project_id=_rule_project.id, match_value="MLD_X",
                         match_type="MODEL"),
            ProjectModel(project_id=_rule_project.id, match_value="MLD_X",
                         match_type="PRODUCT"),
        ])
        db_session.commit()
        assert resolve_project_id(db_session, "MLD_X", product="MLD_X") == _rule_project.id

    def test_product_dual_ownership_rejected(self, db_session, _rule_project):
        other = self._two_projects(db_session, _rule_project)
        db_session.add(ProjectModel(
            project_id=_rule_project.id, match_value="MLD-LX3-Movi",
            match_type="PRODUCT"))
        db_session.commit()
        with pytest.raises(IntegrityError):
            db_session.add(ProjectModel(
                project_id=other.id, match_value="MLD-LX3-Movi",
                match_type="PRODUCT"))
            db_session.commit()
        db_session.rollback()

    def test_resolve_rules_orders_product_first(self, db_session, _rule_project):
        other = self._two_projects(db_session, _rule_project)
        db_session.add_all([
            ProjectModel(project_id=_rule_project.id, match_value="MLD_LX3",
                         match_type="MODEL"),
            ProjectModel(project_id=other.id, match_value="MLD-LX3-Movi",
                         match_type="PRODUCT"),
        ])
        db_session.commit()
        rows = resolve_rules(db_session, "MLD_LX3", product="MLD-LX3-Movi")
        assert [r.match_type for r in rows] == ["PRODUCT", "MODEL"]


class TestDeviceProjectIdExpr:
    """SQL 表达式路径（join/EXISTS 消费方的共享内核）。

    回归守卫：相关子查询必须引用**外层**设备行——历史上裸写
    `select().where(col == Device.x)` 会被展开成 `FROM project_model, device`
    笛卡尔积（unassigned 恒 0 / 归属全局串号）。
    """

    def _mk(self, db_session, serial, model, product):
        from backend.models.host import Device
        d = Device(serial=serial, model=model, product=product, status="ONLINE")
        db_session.add(d)
        db_session.commit()
        return d

    def test_product_first_then_model(self, db_session, _rule_project):
        from sqlalchemy import select
        other = TestProject(project_key="RULE-D", display_name="d", source="USER")
        db_session.add(other)
        db_session.commit()
        db_session.add_all([
            ProjectModel(project_id=_rule_project.id, match_value="MLD_LX3",
                         match_type="MODEL"),
            ProjectModel(project_id=other.id, match_value="MLD-LX3-Movi",
                         match_type="PRODUCT"),
        ])
        db_session.commit()
        movi = self._mk(db_session, "attr-movi", "MLD_LX3", "MLD-LX3-Movi")
        plain = self._mk(db_session, "attr-plain", "MLD_LX3", None)
        entel = self._mk(db_session, "attr-entel", "MLD_LX3", "MLD-LX3-Entel")
        from backend.models.host import Device
        rows = db_session.execute(
            select(Device.serial, device_project_id_expr(Device.model, Device.product))
            .where(Device.serial.in_([movi.serial, plain.serial, entel.serial]))
        ).all()
        got = dict(rows)
        assert got[movi.serial] == other.id          # PRODUCT 行覆盖 MODEL 行
        assert got[plain.serial] == _rule_project.id  # 无 product → MODEL 回退
        assert got[entel.serial] == _rule_project.id  # product 无规则 → MODEL 回退

    def test_expr_per_device_not_global(self, db_session, _rule_project):
        """跨设备隔离：一台的 product 规则不得把另一台同型号设备带跑。"""
        from sqlalchemy import select
        from backend.models.host import Device
        other = TestProject(project_key="RULE-E", display_name="e", source="USER")
        db_session.add(other)
        db_session.commit()
        db_session.add(ProjectModel(project_id=other.id,
                                    match_value="MLD-LX3-Movi",
                                    match_type="PRODUCT"))
        db_session.commit()
        self._mk(db_session, "attr-x-movi", "MLD_LX3", "MLD-LX3-Movi")
        self._mk(db_session, "attr-y-plain", "MLD_LX3", "MLD-LX3")
        q = (select(Device.serial)
             .where(device_project_id_expr(Device.model, Device.product) == other.id))
        assert [r[0] for r in db_session.execute(q).all()] == ["attr-x-movi"]
