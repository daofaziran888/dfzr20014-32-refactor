"""业务路由汇总：所有模块共用一套资源路由，由领域服务完成分派。"""
from __future__ import annotations

from app.routers import abnormal_marking, resource

# 固定前缀的异常落标路由必须放在通用 /api/{module} 资源路由之前，
# 否则会被动态路径抢先匹配。
ROUTERS = [abnormal_marking, resource]
