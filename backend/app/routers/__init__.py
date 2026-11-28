"""业务路由汇总：所有模块共用一套资源路由，由领域服务完成分派。"""
from __future__ import annotations

from app.routers import cross_module, equipment_access, equipment_mgmt_access, resource

ROUTERS = [equipment_access, equipment_mgmt_access, cross_module, resource]
