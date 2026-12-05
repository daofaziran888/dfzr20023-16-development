"""业务路由汇总：过磅计价专用路由 + 所有模块共用一套资源路由 + 跨模块API路由。"""
from __future__ import annotations

from app.routers import weighing
from app.routers import resource
from app.routers import cross_module

# 过磅计价路由含有 /api/feed_purchase/weighing/... 等专用路径，
# 必须先于 resource 的 /api/{module}/{entry_id} 动态路由注册。
ROUTERS = [weighing, resource, cross_module]

# Export resource router for backward compatibility
router = resource.router
