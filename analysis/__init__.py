"""独立技术分析模块（可选加载）。

与主程序零耦合：
- 只读 analysis/data 下的 parquet，按需向新浪补齐并原子写回；
- 所有缓存/日志写在 analysis/cache；
- 路由统一挂在 /api/analysis/* 与 /analysis，主程序只做一次受保护的 include_router。
"""

__version__ = "0.1.0"
