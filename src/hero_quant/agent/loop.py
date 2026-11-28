"""AgentLoop 状态机：驱动 LLM↔工具往返循环直至满足终止条件。

在架构中的位置：agent 层核心循环，承接上游 goal 与上下文，串联 LLM 流式输出、
TOOL_REGISTRY 工具调度、GroundingLedger 价格校验、ContextManager 上下文压缩、
TraceWriter 轨迹落盘、RetryPolicy 重试与 BudgetBreaker 预算熔断。

关键设计决策：控制点覆盖迭代上限、token 预算、截断与中止；token 粗估按 ~4 字符/token（JSON 序列化长度 //4）；
只读工具并发执行且受 spec.timeoutMs 约束，写工具串行；重试/退避与错误收敛统一收口为 tool_error。
"""

from __future__ import annotations

import concurrent.futures
import logging
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

from .grounding import GroundingError as _GroundingError
from hero_quant.tools.registry import execute_tool_call as _execute_tool_call

# 模块加载时预导入 RetryPolicy，避免 run() 热路径临时导入导致并行场景壁时间超过 0.35s
try:
    from .policies import RetryPolicy as _RetryPolicy  # type: ignore
except Exception:  # pragma: no cover
    _RetryPolicy = None  # type: ignore

# P0-1：工具结果 -> 证据账本的 ingest 失败面。GroundingError 是账本契约异常（缺 provenance /
# 非数值 close 等），其余为形状异常（bars 非 list、provenance 非 dict 等）；刻意不用
# Exception 兜全量，避免把真实 bug 静默吞掉。
_GROUNDING_INGEST_ERRORS = (_GroundingError, TypeError, ValueError, KeyError, AttributeError, IndexError)

try:
    import structlog as _structlog  # type: ignore

    _slog = _structlog.get_logger(__name__)
except Exception:  # pragma: no cover — 最小环境无 structlog
    _slog = None  # type: ignore

_CHAIN = "A"  # F线分级：本文件为问答链核心循环（AgentLoop.run）


def _warn(op, msg, *args, **fields):
    """F线分级告警（D线 risk 同款 schema）：stdlib warning 为主（caplog 兼容），structlog
    结构化为辅（error_code + chain；trace_id 由 server.py contextvars 自动透传）。PII 约束：
    只传非敏感字段，禁 goal/prompt/记忆原文。"""
    _exc_info = fields.pop("exc_info", None)
    try:
        logging.getLogger(__name__).warning(msg, *args, exc_info=_exc_info)
    except Exception:
        pass
    if _slog is None:
        return
    try:
        _slog.warning(op, error_code=op, chain=fields.pop("chain", _CHAIN), exc_info=_exc_info, **fields)
    except Exception:
        pass


def estimate_tokens(text: Any) -> int:
    """估算文本 token 数，约 4 字符/token（JSON 序列化长度 //4 粗估）。

    支持 str、消息列表及其他类型，异常时回退为 str(text) 长度 //4。
    Fail-visible: logs serialization failures instead of silent fallback.
    """
    if isinstance(text, list):
        import json

        try:
            dumped = json.dumps(text, ensure_ascii=False, default=str)
            # Guard against huge payloads causing negative or overflow
            if not isinstance(dumped, str):
                dumped = str(dumped)
            return max(0, len(dumped) // 4)
        except Exception as exc:
            logging.getLogger(__name__).warning("estimate_tokens json dump failed: %s", exc, exc_info=True)
            try:
                return max(0, len(str(text)) // 4)
            except Exception as exc2:
                logging.getLogger(__name__).warning("estimate_tokens str fallback failed: %s", exc2, exc_info=True)
                return 0
    if isinstance(text, str):
        return max(0, len(text) // 4)
    if text is None:
        return 0
    # 中文：bytes 需先解码再计字符
    if isinstance(text, (bytes, bytearray)):
        try:
            return max(0, len(text.decode("utf-8", errors="ignore")) // 4)
        except Exception as exc:
            logging.getLogger(__name__).debug("estimate_tokens bytes decode failed: %s", exc)
            return max(0, len(str(text)) // 4)
    # 中文：dict 需 JSON 序列化后计长度，避免 len(dict)//4 少计
    if isinstance(text, dict):
        import json as _js

        try:
            dumped = _js.dumps(text, ensure_ascii=False, default=str)
            if not isinstance(dumped, str):
                dumped = str(dumped)
            return max(0, len(dumped) // 4)
        except Exception as exc:
            logging.getLogger(__name__).warning("estimate_tokens dict dump failed: %s", exc, exc_info=True)
            try:
                return max(0, len(str(text)) // 4)
            except Exception as exc2:
                logging.getLogger(__name__).warning("estimate_tokens str fallback failed: %s", exc2, exc_info=True)
                return 0
    try:
        return max(0, len(text) // 4)  # type: ignore[arg-type]
    except Exception as exc:
        logging.getLogger(__name__).debug("estimate_tokens len failed for %r: %s", type(text).__name__, exc)
        try:
            return max(0, len(str(text)) // 4)
        except Exception as exc2:
            logging.getLogger(__name__).warning("estimate_tokens final fallback failed: %s", exc2, exc_info=True)
            return 0


@dataclass
class LoopResult:
    """AgentLoop 单次执行的返回结果，承载终止状态、输出文本与校验/用量信息。"""

    terminated: bool
    iterations: int
    text: str = ""
    reason: str = ""
    metrics: Optional[Dict[str, Any]] = None
    grounding_verified: bool = False
    trace_path: Optional[str] = None
    token_count: int = 0
    # PR-105/115：后端 usage 累计（`{"input_tokens": n, "output_tokens": m}`）。
    # 只透出循环内真实累计值；后端没给 usage（全 0）时保持 None，绝不用
    # `estimate_tokens(buffer)` 冒充计量——成本/预算记账必须可追溯到后端。
    llm_usage: Optional[Dict[str, int]] = None


class AgentLoop:
    """Agent 状态机，驱动 LLM 流式输出与工具执行的往返循环直至终止。

    主循环控制点（按执行顺序，触发时对应 reason）：
    1) 壁时间预算检查 -> wall_time_budget_exceeded
    2) 最大轮次检查 -> max_iterations
    3) token 上限检查（buffer/context 估算）-> token_limit（附 TRUNCATED 标识）
    4) 用户停止信号（_stop_requested / llm.should_stop）-> user_stop
    5) LLM 调用与重试（RetryPolicy.should_retry + 指数退避）失败 -> llm_error
    6) 流式增量累积与 token 计数（含中途 token_limit 熔断）
    7) 工具调用执行（并发只读/串行写入、timeout 熔断、脱敏落盘，异常统一为 tool_error）
    8) 接地性校验（GroundingLedger.assert_price）失败进入纠正轮，耗尽轮次 -> grounding_failed
    9) 上下文压缩（ContextManager.compact，阈值 > token_limit*0.8）
    10) 预算熔断（BudgetBreaker.should_fallback）-> budget_fallback
    11) 工具成功且校验通过或纯文本有输出 -> completed；graph 委托失败 -> graph_error
    """

    def __init__(
        self,
        llm,
        max_iterations=5,
        token_limit=60000,
        trace=None,
        context_manager=None,
        grounding=None,
        use_graph=False,
        graph=None,
        budget_breaker=None,
        retry_policy=None,
        memory_store=None,
        skills_loader=None,
        dedup_store=None,
        checkpoint=None,
        checkpointer=None,
        checkpoint_tenant="default",
        checkpoint_thread=None,
        **kwargs: Any,
    ):
        self.llm = llm
        # Validate max_iterations with fail-visible logging
        try:
            self.max_iterations = int(max_iterations) if max_iterations is not None else 5
            if self.max_iterations <= 0:
                logging.getLogger(__name__).warning("max_iterations %r <=0 clamped to 5", max_iterations)
                self.max_iterations = 5
        except (ValueError, TypeError) as exc:
            logging.getLogger(__name__).warning("invalid max_iterations %r: %s, using 5", max_iterations, exc, exc_info=True)
            self.max_iterations = 5
        # Validate token_limit: must be positive int or None (unlimited). Unsafe casts coerced with warning.
        if token_limit is None:
            self.token_limit = None
        else:
            try:
                tl = int(token_limit)
                if tl <= 0:
                    logging.getLogger(__name__).warning("token_limit %r <=0 treated as unlimited", token_limit)
                    self.token_limit = None
                else:
                    self.token_limit = tl
            except (ValueError, TypeError) as exc:
                logging.getLogger(__name__).warning("invalid token_limit %r: %s, using 60000", token_limit, exc, exc_info=True)
                self.token_limit = 60000
        self.trace = trace
        # T4-2 trace默认回灌：None 视为未显式关闭，默认落盘；
        # 显式关闭（trace=False / enable_trace=False / HERO_TRACE_ENABLED=0）才不写。
        _trace_opt_out = kwargs.pop("enable_trace", None)
        if _trace_opt_out is None:
            _trace_opt_out = kwargs.pop("trace_enabled", None)
        try:
            from .trace import is_trace_disabled as _is_trace_disabled

            self._trace_opted_out = bool(_is_trace_disabled(self.trace) or _is_trace_disabled(_trace_opt_out))
        except Exception:
            self._trace_opted_out = self.trace is False or _trace_opt_out is False
        # 兼容历史别名：context / contextManager
        if context_manager is None and "context" in kwargs:
            context_manager = kwargs.pop("context")
        if context_manager is None and "contextManager" in kwargs:
            context_manager = kwargs.pop("contextManager")
        self.context_manager = context_manager
        # 对外同时暴露 .context 以兼容旧调用方
        self.context = context_manager
        self.grounding = grounding
        self.use_graph = bool(use_graph)
        self.graph = graph
        self.budget_breaker = budget_breaker
        self.retry_policy = retry_policy
        # 兼容驼峰别名 budgetBreaker / retryPolicy
        if self.budget_breaker is None and "budgetBreaker" in kwargs:
            self.budget_breaker = kwargs.pop("budgetBreaker")
        if self.retry_policy is None and "retryPolicy" in kwargs:
            self.retry_policy = kwargs.pop("retryPolicy")
        # Wave4: memory wiring — 每轮 recall + 结束 writeback
        # prefer explicit signature param, fallback to kwargs aliases
        _ms_alias = kwargs.pop("memory", None)
        if _ms_alias is None:
            _ms_alias = kwargs.pop("memoryStore", None)
        if _ms_alias is None:
            _ms_alias = kwargs.pop("memory_store", None)
        if memory_store is not None:
            self.memory_store = memory_store
        elif _ms_alias is not None:
            self.memory_store = _ms_alias
        else:
            self.memory_store = None
        _sl_alias = kwargs.pop("skills", None)
        if _sl_alias is None:
            _sl_alias = kwargs.pop("skillsLoader", None)
        if _sl_alias is None:
            _sl_alias = kwargs.pop("skills_loader", None)
        if skills_loader is not None:
            self.skills_loader = skills_loader
        elif _sl_alias is not None:
            self.skills_loader = _sl_alias
        else:
            self.skills_loader = None
        # P0-4：工具调用幂等账本（None = 与接线前完全一致；生产由 server 装配）
        self.dedup_store = dedup_store
        # S2 checkpoint 显式接线：旧实现经 **kwargs 收下后直接丢弃（全文 0 处 checkpoint），
        # saver 成了装饰。这里显式保存，并由 run() 每轮迭代结束 put 一次。
        _ckpt_alias = checkpointer if checkpointer is not None else kwargs.pop("checkpointer", None)
        if _ckpt_alias is None:
            _ckpt_alias = kwargs.pop("checkpoint_saver", None)
        self.checkpoint = checkpoint if checkpoint is not None else _ckpt_alias
        self.checkpoint_tenant = str(checkpoint_tenant or "default").strip() or "default"
        self.checkpoint_thread = str(checkpoint_thread or "agentloop").strip() or "agentloop"
        # fail-closed 记账：put 失败不吞错，收尾计入 LoopResult.reason/metrics
        self._checkpoint_errors: List[str] = []
        self._ckpt_seq = 0
        self._ckpt_goal_hash = ""
        # 回放兼容：支持 replay_path / replay_from / replay_file 及 replay 标志的多种写法
        _replay_path = kwargs.pop("replay_path", None)
        if _replay_path is None:
            _replay_path = kwargs.pop("replay_from", None)
        if _replay_path is None:
            _replay_path = kwargs.pop("replay_file", None)
        _replay_flag = kwargs.pop("replay", None)
        if _replay_path is None and isinstance(_replay_flag, (str, Path)):
            _replay_path = _replay_flag
        # replay 白名单：允许目录 via allow_root/replay_root 参数化，否则默认 replays 目录
        _allow_root = kwargs.pop("allow_root", None)
        if _allow_root is None:
            _allow_root = kwargs.pop("replay_root", None)
        if _allow_root is None:
            _allow_root = kwargs.pop("replay_allow_root", None)
        if _allow_root is None:
            _allow_root = kwargs.pop("allow_replay_root", None)
        def _resolve_allow_dir() -> Path:
            # 安全：allow_root 仅接受受信部署配置，拒绝 "/"、"~" 及项目根外路径；
            # 显式 allow_root 若不可信则回退默认 replays 目录，绝不混入用户输入。
            if _allow_root is not None:
                try:
                    cand = Path(_allow_root).resolve()
                    # 拒绝文件系统根与用户家目录等过宽根
                    if cand == cand.anchor or str(cand) == str(Path.home().resolve()):
                        logging.getLogger(__name__).warning(
                            "allow_root %r too broad, falling back to default replays dir", _allow_root)
                    else:
                        proj = Path.cwd().resolve()
                        try:
                            cand.relative_to(proj)
                            return cand
                        except (ValueError, TypeError):
                            pass
                        # 允许系统临时目录（回放件场景）与 replays 同名目录
                        try:
                            import tempfile as _tf
                            tmp = Path(_tf.gettempdir()).resolve()
                            try:
                                cand.relative_to(tmp)
                                return cand
                            except (ValueError, TypeError):
                                pass
                        except Exception:
                            pass  # intentional: 临时目录探测 best-effort（导入/解析失败即不认 tmp）
                        if cand.name == "replays":
                            return cand
                        logging.getLogger(__name__).warning(
                            "allow_root %r outside trusted roots, falling back to default replays dir", _allow_root)
                except Exception as exc:
                    logging.getLogger(__name__).warning("allow_root resolve failed for %r: %s", _allow_root, exc, exc_info=True)
            cand = Path("replays").resolve()
            try:
                if cand.exists():
                    return cand
            except Exception as exc:
                logging.getLogger(__name__).warning("replays dir check failed: %s", exc, exc_info=True)
            return (Path.cwd() / "replays").resolve()
        if _replay_path is not None:
            p = Path(_replay_path).resolve()
            allow = _resolve_allow_dir()
            # 校验路径穿越：必须在白名单目录内（允许显式 allow_root 或默认 replays，或系统临时目录）
            try:
                is_inside = p.is_relative_to(allow)
            except AttributeError:
                try:
                    p.relative_to(allow)
                    is_inside = True
                except (ValueError, TypeError):
                    is_inside = False
            if not is_inside and _allow_root is None:
                # 仅当 HERO_ALLOW_TMP_REPLAY=1 时才允许 tmp 回退，避免默认过宽的 /tmp 任意文件读取
                import os as _replay_os2

                if _replay_os2.environ.get("HERO_ALLOW_TMP_REPLAY") == "1":
                    try:
                        import tempfile

                        tmp = Path(tempfile.gettempdir()).resolve()
                        try:
                            is_inside = p.is_relative_to(tmp)
                        except AttributeError:
                            try:
                                p.relative_to(tmp)
                                is_inside = True
                            except (ValueError, TypeError):
                                is_inside = False
                    except Exception:
                        pass  # intentional: tmp 回退探测 best-effort；失败即保持外部判定（fail-closed）
            if not is_inside:
                raise ValueError(f"replay_path outside allowed directory: {p} not in {allow}")
            self._replay_path = p
        else:
            self._replay_path = None
        self.replay_path = self._replay_path
        # 用户主动停止信号
        self._stop_requested = bool(kwargs.pop("stop_requested", False))
        # 壁时间预算：优先级 kwargs > 环境变量 > Settings
        _wt = kwargs.pop("wall_time_budget", None)
        if _wt is None:
            _wt = kwargs.pop("wall_time_budget_seconds", None)
        if _wt is None:
            _wt = kwargs.pop("wallTimeBudget", None)
        if _wt is None:
            try:
                import os as _os

                raw = _os.environ.get("HERO_WALL_TIME_BUDGET", _os.environ.get("HERO_WALL_TIME_BUDGET_SECONDS", "")).strip()
                if raw:
                    _wt = float(raw)
            except Exception as exc:
                logging.getLogger(__name__).warning("wall_time env parse failed: %s", exc, exc_info=True)
                _wt = None
        if _wt is None:
            try:
                from hero_quant.config.settings import Settings as _S

                _s = _S()
                _wt = getattr(_s, "wall_time_budget_seconds", None) or getattr(_s, "wall_time_budget", None)
            except Exception as exc:
                logging.getLogger(__name__).debug("wall_time Settings fallback failed: %s", exc)
                _wt = None
        # 归一化：0 或负数视为不限时
        try:
            if _wt is not None:
                _wt_f = float(_wt)
                self.wall_time_budget = _wt_f if _wt_f > 0 else None
            else:
                self.wall_time_budget = None
        except Exception as exc:
            logging.getLogger(__name__).warning("wall_time budget normalize failed for %r: %s", _wt, exc, exc_info=True)
            self.wall_time_budget = None
        self.wall_time_budget_seconds = self.wall_time_budget
        self._truncated = False
        # 延迟初始化轨迹写入器
        self._trace_writer = None
        self._init_trace_writer()

    def _init_trace_writer(self):
        """初始化轨迹写入器：默认回灌（trace=None 时建默认writer），显式关闭才不写。

        兼容 TraceWriter 实例、类鸭类型对象及路径字符串；回灌失败只告警不阻断。
        """

        if getattr(self, "_trace_opted_out", False):
            self._trace_writer = None
            return
        if self.trace is None:
            # 默认回灌：本地 trace_dir（HERO_TRACE_DIR > ./traces > tempdir）
            try:
                from .trace import TraceWriter, default_trace_dir

                p = default_trace_dir() / "trace.jsonl"
                self._trace_writer = TraceWriter(p)
            except Exception as exc:
                logging.getLogger(__name__).warning("default TraceWriter init failed (warn-only): %s", exc, exc_info=True)
                self._trace_writer = None
            return
        # 已是具备 append/path 的 TraceWriter
        if hasattr(self.trace, "append") and hasattr(self.trace, "path"):
            self._trace_writer = self.trace
            return
        if hasattr(self.trace, "append") and callable(getattr(self.trace, "append")):
            # 仅有 append 的鸭类型写入器
            self._trace_writer = self.trace
            return
        if self.trace is True:
            # trace=True 显式开启：与 None 同走默认回灌
            try:
                from .trace import TraceWriter, default_trace_dir

                p = default_trace_dir() / "trace.jsonl"
                self._trace_writer = TraceWriter(p)
            except Exception as exc:
                logging.getLogger(__name__).warning("default TraceWriter init failed (warn-only): %s", exc, exc_info=True)
                self._trace_writer = None
            return
        # 路径字符串/Path 则构造 TraceWriter
        try:
            from .trace import TraceWriter

            p = Path(self.trace) if isinstance(self.trace, (str, Path)) else Path(str(self.trace))
            self._trace_writer = TraceWriter(p)
        except Exception as exc:
            logging.getLogger(__name__).warning("TraceWriter init failed for %r: %s", self.trace, exc, exc_info=True)
            self._trace_writer = None

    def _ensure_trace_writer(self):
        """返回已初始化的轨迹写入器。"""

        return self._trace_writer

    def inject(self, query: str):
        """Wave4: 每轮 recall 注入 — 调用 MemoryStore.recall/search 并写入 context/trace。"""
        if self.memory_store is None:
            return []
        try:
            fn = getattr(self.memory_store, "recall", None)
            if fn is None or not callable(fn):
                fn = getattr(self.memory_store, "search", None)
            if fn is None or not callable(fn):
                return []
            # 兼容 recall(query) / recall(query, top_k) / search(query)
            try:
                hits = fn(query)
            except TypeError:
                try:
                    hits = fn(query, top_k=5)
                except Exception:
                    hits = fn(query)
            if hits is None:
                hits = []
            # 透传 skills_digest 到 context prompt (Wave5 加固：确保 prompt 含 digest)
            if self.skills_loader is not None and self.context_manager is not None:
                try:
                    sd = self.skills_loader.get_descriptions()
                    if sd:
                        sd_str = str(sd).strip()
                        if sd_str:
                            # 注入到 context_manager，确保后续 build_system_prompt 含 digest
                            try:
                                if hasattr(self.context_manager, "add"):
                                    self.context_manager.add("system", f"[skills_digest] {sd_str[:2000]}")
                            except Exception as exc:
                                logging.getLogger(__name__).debug(
                                    "skills_digest inject failed error_code=skills_digest_inject_failed: %s", exc
                                )
                            # 尽力确保 build_system_prompt 透传
                            try:
                                if hasattr(self.context_manager, "build_system_prompt"):
                                    # 触发一次带 skills_digest 的 prompt 构建以校验含 digest
                                    try:
                                        _prompt = self.context_manager.build_system_prompt(skills_digest=sd_str)
                                        # 若仍不含则再通过 add 补偿
                                        if sd_str not in _prompt and hasattr(self.context_manager, "add"):
                                            self.context_manager.add("system", f"[skills_digest] {sd_str[:500]}")
                                    except TypeError:
                                        # 兼容无参签名
                                        try:
                                            _prompt2 = self.context_manager.build_system_prompt()
                                            if sd_str not in str(_prompt2) and hasattr(self.context_manager, "add"):
                                                self.context_manager.add("system", f"[skills_digest] {sd_str[:500]}")
                                        except Exception as exc:
                                            logging.getLogger(__name__).debug(
                                                "skills_digest compensate failed error_code=skills_digest_compensate_failed: %s",
                                                exc,
                                            )
                            except Exception as exc:
                                logging.getLogger(__name__).debug(
                                    "skills_digest prompt build failed error_code=skills_digest_prompt_build_failed: %s",
                                    exc,
                                )
                            # trace for audit
                            tw2 = self._ensure_trace_writer()
                            if tw2 is not None:
                                try:
                                    tw2.append({"type": "skills_digest", "digest": sd_str[:500]})
                                except Exception as exc:
                                    logging.getLogger(__name__).debug(
                                        "skills_digest trace append failed error_code=skills_digest_trace_append_failed: %s",
                                        exc,
                                    )
                except Exception as exc:
                    logging.getLogger(__name__).debug(
                        "skills_digest block failed error_code=skills_digest_block_failed: %s", exc
                    )
            # 注入到 context_manager
            if isinstance(hits, list) and hits and self.context_manager is not None:
                try:
                    for h in hits[:3]:
                        content = ""
                        if isinstance(h, dict):
                            content = h.get("content", "") or h.get("text", "") or str(h)
                        else:
                            content = str(h)
                        if content and hasattr(self.context_manager, "add"):
                            self.context_manager.add("system", f"[memory recall] {content[:500]}")
                except Exception as exc:
                    _warn(
                        "memory_recall_context_inject_failed",
                        "memory recall context inject failed error_code=memory_recall_context_inject_failed: %s",
                        exc,
                    )
            # trace
            tw = self._ensure_trace_writer()
            if tw is not None:
                try:
                    tw.append({"type": "memory_recall", "query": query[:200] if isinstance(query, str) else str(query)[:200], "hits": len(hits) if isinstance(hits, list) else 0})
                except Exception as exc:
                    _warn(
                        "memory_recall_trace_append_failed",
                        "memory recall trace append failed error_code=memory_recall_trace_append_failed: %s",
                        exc,
                    )
            return hits
        except Exception as exc:
            _warn(
                "memory_recall_failed",
                "memory recall failed, returning empty hits error_code=memory_recall_failed: %s",
                exc,
            )
            return []

    def _writeback(self, text: str):
        """Wave4: 结束时 writeback — 尽力写入 MemoryStore，不抛异常。"""
        if self.memory_store is None or not text:
            return
        try:
            # prefer write, fallback to writeback / store
            fn = getattr(self.memory_store, "write", None)
            if fn is None:
                fn = getattr(self.memory_store, "writeback", None)
            if fn is None:
                fn = getattr(self.memory_store, "store", None)
            if fn is None or not callable(fn):
                return
            # MemoryStore.write(key, content) — key derived
            try:
                import time as _t
                key = f"loop:{int(_t.time())}"
                try:
                    fn(key, text[:2000])
                except TypeError:
                    # maybe fn(content) single arg
                    try:
                        fn(text[:2000])
                    except Exception:
                        fn(key, text[:2000])
            except Exception:
                pass
            tw = self._ensure_trace_writer()
            if tw is not None:
                try:
                    tw.append({"type": "memory_writeback", "chars": len(text)})
                except Exception:
                    pass
        except Exception:
            pass

    def request_stop(self):
        """请求终止循环，下次迭代进入 user_stop 分支。"""

        self._stop_requested = True

    def _call_llm(self, goal: str):
        """调用 LLM 获取流式输出，兼容多种方法名与参数签名。"""

        # 按优先级尝试不同方法名，兼容不同 LLM 适配器
        for method_name in ("stream_chat", "invoke", "chat", "__call__"):
            fn = getattr(self.llm, method_name, None)
            if fn is None or not callable(fn):
                continue
            # 兼容位置参数、消息字典与关键字参数三种调用形式
            try:
                res = fn(goal)
            except TypeError:
                try:
                    res = fn({"messages": [{"role": "user", "content": goal}]})
                except Exception:
                    try:
                        res = fn(prompt=goal)
                    except Exception as e:
                        raise e
            return res
        raise AttributeError("llm has no stream_chat/invoke/chat method")

    def _normalize_stream(self, stream) -> List[Dict[str, Any]]:
        """将 LLM 返回归一化为可迭代的 chunk 字典序列。"""

        if stream is None:
            return []
        if isinstance(stream, dict):
            return [stream]
        if isinstance(stream, str):
            return [{"type": "text", "text": stream}]
        return stream  # type: ignore[return-value]

    # ---- P0-1：工具执行路径 -> 证据账本（GroundingLedger.ingest）接线 ----
    # 背景：run() 每轮末用 grounding.assert_price 校验 buffer，但此前 src/ 内无任何
    # ingest 调用方，账本恒空 -> grounding_verified 恒 False -> 纠正轮 -> grounding_failed。

    @staticmethod
    def _coerce_grounding_symbol(raw: Any) -> str:
        """归一 symbol：去空白后必须非空字符串，否则视为缺失（不猜、不兜默认标的）。"""
        if not isinstance(raw, str):
            return ""
        return raw.strip()

    @staticmethod
    def _append_grounding_trace(trace_writer: Any, event: Dict[str, Any]) -> None:
        """账本相关 trace 落盘 best-effort：失败只 debug，绝不影响证据与主循环。"""
        if trace_writer is None:
            return
        try:
            trace_writer.append(event)
        except (AttributeError, TypeError, ValueError, OSError) as exc:
            logging.getLogger(__name__).debug(
                "grounding trace append failed error_code=grounding_trace_append_failed: %s", exc
            )

    def _grounding_ingest_entries(
        self, args: Optional[Dict[str, Any]], result: Dict[str, Any]
    ) -> List[tuple[str, List[Any], Dict[str, Any]]]:
        """从工具返回体提取可入账的 (symbol, bars, provenance) 列表。

        只认 tools/market_data.py 里真实存在的三种形状：
        - 单标的 {"bars": [...], "provenance": {...}, "ok": bool}（get_market_data）
        - 批量   {"data": {sym: {"bars","provenance","ok"}}, "ok": bool}（get_bars_range）
        - 裸映射 {sym: {"bars","provenance","ok"}}

        ok 门（fail-closed）：单标的看顶层 ok —— 合成回退会给 ok=False，不得当 live 证据；
        批量按逐 symbol ok 判定 —— get_bars_range 的顶层 ok 是 all_ok（全成功才 True），
        拿它当门会让单个 symbol 回退拖死其它真数据。
        symbol 优先级：调用 args["symbol"] > 条目 provenance["symbol"] > 批量键名。
        """
        entries: List[tuple[str, List[Any], Dict[str, Any]]] = []
        bars = result.get("bars")
        if isinstance(bars, list) and bars:
            provenance = result.get("provenance")
            if isinstance(provenance, dict) and result.get("ok") is True:
                symbol = self._coerce_grounding_symbol((args or {}).get("symbol")) or self._coerce_grounding_symbol(
                    provenance.get("symbol")
                )
                if symbol:
                    entries.append((symbol, bars, provenance))
            return entries
        payload = result.get("data")
        if not isinstance(payload, dict):
            payload = result
        for raw_symbol, item in payload.items():
            if not isinstance(item, dict) or item.get("ok") is not True:
                continue
            item_bars = item.get("bars")
            item_provenance = item.get("provenance")
            if not isinstance(item_bars, list) or not item_bars or not isinstance(item_provenance, dict):
                continue
            symbol = self._coerce_grounding_symbol(item_provenance.get("symbol")) or self._coerce_grounding_symbol(
                raw_symbol
            )
            if symbol:
                entries.append((symbol, item_bars, item_provenance))
        return entries

    def _ingest_grounding_from_tool_result(
        self,
        tool_name: str,
        args: Optional[Dict[str, Any]],
        result: Any,
        err: Optional[Exception],
        trace_writer: Any,
        iteration: int,
    ) -> None:
        """把成功工具结果里的 bars 灌进证据账本（P0-1 唯一接线点）。

        只在 err is None 且返回体为 dict 时尝试；每个 symbol 独立 ingest，
        失败按 _GROUNDING_INGEST_ERRORS 窄捕获并记 trace + warning，绝不中断主循环，
        本轮仍走 run() 原有的 assert_price 校验逻辑（本函数不改变终止/纠正判定）。
        """
        if self.grounding is None or err is not None or not isinstance(result, dict):
            return
        for symbol, bars, provenance in self._grounding_ingest_entries(args, result):
            try:
                self.grounding.ingest(symbol, bars, provenance)
            except _GROUNDING_INGEST_ERRORS as exc:
                _warn(
                    "grounding_ingest_error",
                    "grounding ingest rejected tool=%s symbol=%s: %s",
                    tool_name,
                    symbol,
                    exc,
                    exc_info=True,
                    tool=tool_name,
                    symbol=symbol,
                )
                self._append_grounding_trace(
                    trace_writer,
                    {
                        "type": "grounding_ingest_error",
                        "iteration": iteration,
                        "tool": tool_name,
                        "symbol": symbol,
                        "error_code": "grounding_ingest_error",
                        "error": str(exc),
                    },
                )
            else:
                self._append_grounding_trace(
                    trace_writer,
                    {
                        "type": "grounding_ingest",
                        "iteration": iteration,
                        "tool": tool_name,
                        "symbol": symbol,
                        "bars": len(bars),
                        "source": provenance.get("source"),
                        "unit": provenance.get("unit"),
                    },
                )

    # ---- S2 checkpoint 落盘（tenant/thread/seq 三段式，签名见 checkpoint/postgres.py:1187/1285） ----
    @staticmethod
    def _ckpt_segment(raw: Any, default: str) -> str:
        """线程/租户段清洗：三段式禁止 ':' 与空白，非法字符折叠为 '_'，空值回落默认。"""
        try:
            seg = re.sub(r"[^0-9A-Za-z_.-]+", "_", str(raw or "").strip())
        except Exception:
            return default
        return seg or default

    def _ckpt_thread_id(self, seq: int) -> str:
        """workflow:run:tenant —— run 段为纯数字以命中 checkpoint 的 seq 映射。"""
        wf = self._ckpt_segment(self.checkpoint_thread, "agentloop")
        tenant = self._ckpt_segment(self.checkpoint_tenant, "default")
        return f"{wf}:{int(seq)}:{tenant}"

    def _checkpoint_resume_seq(self) -> int:
        """读取同 thread 的 seq 指针（seq=0 的记录），让重启后继续递增而不是覆盖历史。

        fail-closed：读失败记 warning 并计数，从 0 开始，不静默吞异常。
        """
        saver = getattr(self, "checkpoint", None)
        if saver is None:
            return 0
        pointer_id = self._ckpt_thread_id(0)
        try:
            pointer = saver.get(pointer_id)
            if isinstance(pointer, dict):
                return max(0, int(pointer.get("latest_seq") or 0))
        except Exception as exc:  # noqa: BLE001 — 必须记录，不 except pass
            self._checkpoint_errors.append(f"{pointer_id}: resume_read_failed:{type(exc).__name__}")
            _warn(
                "checkpoint_resume_failed",
                "checkpoint resume read failed: %s",
                exc,
                exc_info=True,
            )
        return 0

    def _checkpoint_put(self, seq: int, buffer: str, reason: str, terminated: bool, iterations: int) -> None:
        """每轮迭代结束落一次 checkpoint；失败 fail-closed 记账（不中断主循环）。"""
        saver = getattr(self, "checkpoint", None)
        if saver is None:
            return
        thread_id = self._ckpt_thread_id(seq)
        payload = {
            "version": int(seq),
            "seq": int(seq),
            "iteration": int(iterations),
            "terminated": bool(terminated),
            "reason": str(reason or ""),
            "text": buffer[-4000:] if isinstance(buffer, str) else "",
            "goal_hash": self._ckpt_goal_hash,
        }
        try:
            saver.put(thread_id, payload, {"next": str(reason or "")})
        except Exception as exc:  # noqa: BLE001 — 必须记录并升级到 LoopResult，不 except pass
            self._checkpoint_errors.append(f"{thread_id}: {type(exc).__name__}")
            _warn(
                "checkpoint_put_failed",
                "checkpoint put failed: %s",
                exc,
                thread=thread_id,
                exc_info=True,
            )
            return
        # seq 指针：让同 thread 的下一次启动知道从哪个 seq 续写
        try:
            saver.put(self._ckpt_thread_id(0), {"version": int(seq), "latest_seq": int(seq), "terminated": bool(terminated)}, {})
        except Exception as exc:  # noqa: BLE001
            self._checkpoint_errors.append(f"{self._ckpt_thread_id(0)}: pointer:{type(exc).__name__}")
            _warn(
                "checkpoint_pointer_failed",
                "checkpoint seq pointer failed: %s",
                exc,
                exc_info=True,
            )

    def run(self, goal: str) -> LoopResult:
        """执行主循环，驱动 LLM↔工具往返直至终止条件满足。"""

        # 使用 monotonic 计时避免系统时间跳变影响壁时间预算
        _wall_start = time.monotonic()
        _wall_budget = getattr(self, "wall_time_budget", None)
        def _wall_exceeded() -> bool:
            if _wall_budget is None:
                return False
            try:
                return (time.monotonic() - _wall_start) > float(_wall_budget)
            except Exception:
                return False

        # _wall_remaining removed: budget check uses _wall_exceeded directly (was dead code)

        # 图委托路径，同样受壁时间预算约束
        if self.use_graph:
            # 进入图前先检查壁时间
            if _wall_exceeded():
                _elapsed = time.monotonic() - _wall_start
                try:
                    from hero_quant.metrics import inc_wall_time_exceeded, observe_wall_time

                    inc_wall_time_exceeded("agent_loop")
                    observe_wall_time("agent_loop", float(_elapsed), status="exceeded")
                except Exception:
                    pass
                return LoopResult(terminated=True, iterations=0, text="", reason="wall_time_budget_exceeded", token_count=0)
            res = self._run_graph(goal)
            # 图执行后上报壁时间
            try:
                _elapsed = time.monotonic() - _wall_start
                from hero_quant.metrics import observe_wall_time

                observe_wall_time("agent_loop", float(_elapsed), status=res.reason if res.reason in ("wall_time_budget_exceeded",) else "success")
                if res.reason == "wall_time_budget_exceeded":
                    from hero_quant.metrics import inc_wall_time_exceeded

                    inc_wall_time_exceeded("agent_loop")
            except Exception:
                pass
            # 若图执行期间已超限则覆盖 reason
            if _wall_exceeded() and res.reason == "completed":
                _elapsed = time.monotonic() - _wall_start
                try:
                    from hero_quant.metrics import inc_wall_time_exceeded

                    inc_wall_time_exceeded("agent_loop")
                except Exception:
                    pass
                res.reason = "wall_time_budget_exceeded"
                res.terminated = True
            # S2：graph 委托路径同样落一次 checkpoint（与主循环同 thread/seq 语义）
            self._ckpt_seq = self._checkpoint_resume_seq() + 1
            self._checkpoint_put(self._ckpt_seq, res.text, res.reason, res.terminated, res.iterations)
            if self._checkpoint_errors:
                res.reason = f"{res.reason};checkpoint_put_failed"
            return res

        # buffer uses str concat (+=) for simplicity; iterations capped so O(n^2) acceptable, alt is list+join
        buffer = ""
        # P1-9：记录每次工具回显片段，接地校验时从 buffer 剥离。
        tool_echo_fragments: List[str] = []
        iterations = 0
        token_count = 0
        grounding_verified = False
        metrics: Optional[Dict[str, Any]] = None
        reason = "completed"
        terminated = False
        _tool_success_global = False
        # 回放/用量累计：兼容不同字段名的输入/输出 token 计数
        _llm_usage_input = 0
        _llm_usage_output = 0

        trace_writer = self._ensure_trace_writer()

        # S2：同 thread 续跑——从 seq 指针接着写，不覆盖上一轮已落盘的历史。
        self._ckpt_seq = self._checkpoint_resume_seq()
        try:
            import hashlib as _hashlib

            self._ckpt_goal_hash = _hashlib.sha256(str(goal).encode("utf-8")).hexdigest()[:16]
        except Exception:
            self._ckpt_goal_hash = ""

        def _context_tokens() -> int:
            if self.context_manager is None:
                return 0
            try:
                msgs = getattr(self.context_manager, "_messages", None)
                if isinstance(msgs, list):
                    ctx_text = "\n".join(str(m.get("content", "")) for m in msgs)
                    return estimate_tokens(ctx_text)
            except Exception:
                pass
            return 0

        # 回放短路：若提供回放路径则直接复用历史结果，避免真实 LLM 调用
        replay_path = getattr(self, "_replay_path", None)
        if replay_path is not None:
            try:
                import json as _replay_json

                rp = Path(replay_path)
                if rp.is_dir():
                    cand = rp / "llm_usage.json"
                    if cand.exists():
                        rp = cand
                if rp.exists():
                    try:
                        data = _replay_json.loads(rp.read_text(encoding="utf-8"))
                    except Exception:
                        data = {}
                    if isinstance(data, dict):
                        _ru = data.get("llm_usage")
                        if not isinstance(_ru, dict):
                            if "input_tokens" in data or "output_tokens" in data or "prompt_tokens" in data:
                                _ru = data
                            else:
                                _ru = {}
                        # 兼容不同命名：promptTokens/completion_tokens/generated_tokens 等
                        def _to_int(v):
                            try:
                                return int(v)
                            except Exception:
                                return 0

                        _ri = _ru.get("input_tokens")
                        if _ri is None:
                            _ri = _ru.get("prompt_tokens", _ru.get("promptTokens", 0))
                        _ro = _ru.get("output_tokens")
                        if _ro is None:
                            _ro = _ru.get("completion_tokens", _ru.get("generated_tokens", 0))
                        _norm = {"input_tokens": _to_int(_ri), "output_tokens": _to_int(_ro)}
                        # 提取回放文本
                        _rtext = data.get("text", "") or ""
                        if not _rtext and isinstance(data.get("chunks"), list):
                            _parts: list[str] = []
                            for _c in data.get("chunks", []):
                                if isinstance(_c, dict):
                                    _parts.append(_c.get("text", "") or _c.get("content", "") or "")
                                elif isinstance(_c, str):
                                    _parts.append(_c)
                            _rtext = "".join(_parts)
                        buffer = str(_rtext)
                        token_count = estimate_tokens(buffer)
                        if trace_writer is not None:
                            try:
                                trace_writer.append({"type": "llm_usage", "llm_usage": _norm, "iteration": 0})
                            except Exception:
                                pass
                        # 若目标轨迹目录不同则同步落盘 llm_usage.json
                        try:
                            dest_dir = None
                            if trace_writer is not None and hasattr(trace_writer, "dir_path"):
                                dest_dir = Path(trace_writer.dir_path)
                            elif trace_writer is not None and hasattr(trace_writer, "path"):
                                dest_dir = Path(trace_writer.path).parent
                            elif isinstance(self.trace, (str, Path)):
                                _pp = Path(self.trace)
                                dest_dir = _pp.parent if _pp.suffix == ".jsonl" else _pp
                            if dest_dir is not None:
                                dest_dir.mkdir(parents=True, exist_ok=True)
                                out_path = dest_dir / "llm_usage.json"
                                try:
                                    same = rp.resolve() == out_path.resolve()
                                except Exception:
                                    same = False
                                if not same:
                                    _replay_json_out = {"text": buffer, "llm_usage": _norm, "chunks": data.get("chunks", []) if isinstance(data, dict) else []}
                                    out_path.write_text(_replay_json.dumps(_replay_json_out, ensure_ascii=False), encoding="utf-8")
                        except Exception:
                            pass
                        # trace_path for result
                        trace_path_str_r: str | None = None
                        if trace_writer is not None:
                            try:
                                _p = getattr(trace_writer, "path", None)
                                if _p is not None:
                                    trace_path_str_r = str(_p)
                            except Exception:
                                pass
                        elif isinstance(self.trace, (str, Path)):
                            trace_path_str_r = str(self.trace)
                        return LoopResult(
                            terminated=True,
                            iterations=1,
                            text=buffer,
                            reason="completed",
                            metrics=None,
                            grounding_verified=True,
                            trace_path=trace_path_str_r,
                            token_count=token_count,
                        )
            except Exception:
                pass

        # 延迟初始化重试策略，利用模块预导入避免热路径开销
        retry_policy = self.retry_policy
        if retry_policy is None:
            try:
                if _RetryPolicy is not None:
                    retry_policy = _RetryPolicy()
                else:
                    from .policies import RetryPolicy as _RP

                    retry_policy = _RP()
            except Exception:
                retry_policy = None

        # 主循环：按控制点顺序检查终止条件
        while not terminated:
            # 0) 壁时间预算检查
            if _wall_exceeded():
                reason = "wall_time_budget_exceeded"
                terminated = True
                # 上报壁时间超限指标并落盘
                try:
                    _elapsed = time.monotonic() - _wall_start
                    from hero_quant.metrics import inc_wall_time_exceeded, observe_wall_time

                    inc_wall_time_exceeded("agent_loop")
                    observe_wall_time("agent_loop", float(_elapsed), status="exceeded")
                    if trace_writer is not None:
                        trace_writer.append({"type": "wall_time", "reason": "wall_time_budget_exceeded", "elapsed": float(_elapsed), "budget": float(_wall_budget) if _wall_budget else None})
                except Exception:
                    pass
                break
            # 1) 最大轮次检查
            if iterations >= self.max_iterations:
                reason = "max_iterations"
                terminated = True
                break

            # 2) token 上限检查，取 buffer 与 context 的较大值
            if self.token_limit is not None:
                cur_len = estimate_tokens(buffer)
                # 同时估算上下文长度，避免上下文膨胀绕过限制
                ctx_len = _context_tokens()
                effective = max(cur_len, ctx_len)
                if effective >= int(self.token_limit):
                    banner = "TRUNCATED: token_limit exceeded"
                    if not getattr(self, "_truncated", False):
                        # 截断输出并附加截断标识，token_limit转字符数 *4
                        limit = int(self.token_limit)*4
                        buffer = buffer[:limit] + f"\n[{banner}]"
                        self._truncated = True
                    token_count = estimate_tokens(buffer)
                    reason = "token_limit"
                    terminated = True
                    if trace_writer is not None:
                        try:
                            trace_writer.append({"type": "truncated", "reason": "token_limit", "iterations": iterations, "banner": banner})
                        except Exception:
                            pass
                    break

            # 3) 用户停止信号检查
            if getattr(self, "_stop_requested", False):
                reason = "user_stop"
                terminated = True
                break
            # 兼容 LLM 适配器对外暴露的 should_stop 回调
            try:
                if callable(getattr(self.llm, "should_stop", None)) and self.llm.should_stop():  # type: ignore[attr-defined]
                    reason = "user_stop"
                    terminated = True
                    break
            except Exception:
                pass

            iterations += 1

            # 记录迭代起点，便于轨迹回放定位
            if trace_writer is not None:
                try:
                    trace_writer.append({"type": "iteration_start", "iteration": iterations, "goal": goal[:500] if isinstance(goal, str) else str(goal)[:500]})
                except Exception:
                    pass

            # Wave4: 每轮记忆 recall 注入
            try:
                self.inject(goal)
            except Exception:
                pass

            # 4) LLM 流式调用，失败按 RetryPolicy 重试
            stream = None
            last_exc: Optional[Exception] = None
            # 尝试获取流：按 max_attempts 重试
            max_attempts = getattr(retry_policy, "max_attempts", 3) if retry_policy is not None else 3
            acquired = False
            for attempt in range(1, int(max_attempts) + 1):
                try:
                    raw = self._call_llm(goal)
                    stream = self._normalize_stream(raw)
                    acquired = True
                    last_exc = None
                    break
                except (KeyboardInterrupt, SystemExit, GeneratorExit):
                    raise
                except Exception as e:
                    last_exc = e
                    should = False
                    if retry_policy is not None:
                        try:
                            should = bool(retry_policy.should_retry(e, attempt))
                        except Exception:
                            should = attempt < int(max_attempts)
                    else:
                        should = attempt < int(max_attempts)
                    if not should:
                        break
                    # 指数退避，避免对 LLM 瞬时过载
                    if retry_policy is not None:
                        try:
                            retry_policy.sleep(attempt)
                        except Exception:
                            try:
                                time.sleep(min(0.02 * (2 ** (attempt - 1)), 0.5))
                            except Exception:
                                pass
                    else:
                        try:
                            time.sleep(0.02 * attempt)
                        except Exception:
                            pass
            if not acquired:
                # 重试耗尽仍未获取到流（Wave6：超时单独 reason + 指标）
                if last_exc is not None:
                    is_timeout = isinstance(last_exc, TimeoutError)
                    err_type = "llm_timeout" if is_timeout else "llm_error"
                    if trace_writer is not None:
                        try:
                            trace_writer.append({"type": err_type, "iteration": iterations, "error": str(last_exc), "reason": "llm_timeout" if is_timeout else "llm_error"})
                        except Exception:
                            pass
                    # 指标
                    try:
                        if is_timeout:
                            from hero_quant.metrics import inc_llm_timeout

                            inc_llm_timeout(provider="loop")
                    except Exception:
                        pass
                    buffer += f"\n[ERROR: {last_exc}]"
                    token_count = estimate_tokens(buffer)
                    reason = "llm_timeout" if is_timeout else "llm_error"
                    terminated = True
                    break
                stream = []

            # 5) 累积流式增量、更新 token 计数并收集工具调用
            tool_calls_this_iter: List[Dict[str, Any]] = []
            _chunk_error: Optional[Exception] = None
            # 中文：记录本轮起始长度/用量，重试时回滚避免重复拼 partial 与 double-bill
            _iter_start_len = len(buffer)
            _iter_start_token_count = token_count
            _iter_start_usage_in = _llm_usage_input
            _iter_start_usage_out = _llm_usage_output
            try:
                for chunk in stream:  # type: ignore[union-attr]
                    # chunk 可能是 dict/str/对象，需分别处理
                    if isinstance(chunk, dict):
                        # 提取文本增量，兼容 type/text/delta/content 多种形态
                        txt = None
                        if chunk.get("type") == "text" and "text" in chunk:
                            txt = chunk.get("text", "")
                        elif "text" in chunk and chunk.get("type") is None:
                            txt = chunk.get("text", "")
                        elif chunk.get("delta") is not None:
                            txt = str(chunk.get("delta"))
                        elif chunk.get("content") is not None and isinstance(chunk.get("content"), str):
                            if not chunk.get("tool_calls"):
                                txt = str(chunk.get("content"))
                        if txt is not None:
                            buffer += str(txt)
                        # 识别工具调用，兼容多种包裹形态
                        if chunk.get("tool_calls"):
                            tcs = chunk.get("tool_calls")
                            if isinstance(tcs, list):
                                for tc in tcs:
                                    if isinstance(tc, dict):
                                        tool_calls_this_iter.append(tc)
                                    else:
                                        tool_calls_this_iter.append({"name": str(tc), "arguments": {}})
                            elif isinstance(tcs, dict):
                                tool_calls_this_iter.append(tcs)
                        if chunk.get("type") == "tool_call":
                            tool_calls_this_iter.append(chunk)
                        if chunk.get("type") == "tool_calls" and chunk.get("calls"):
                            for tc in chunk.get("calls", []):
                                if isinstance(tc, dict):
                                    tool_calls_this_iter.append(tc)
                        # 累计用量，兼容 usage_metadata/usage/prompt_tokens 等字段
                        try:
                            _um = None
                            if chunk.get("usage_metadata") is not None and isinstance(chunk.get("usage_metadata"), dict):
                                _um = chunk.get("usage_metadata")
                            elif chunk.get("usage") is not None and isinstance(chunk.get("usage"), dict):
                                _um = chunk.get("usage")
                            elif "input_tokens" in chunk or "prompt_tokens" in chunk or "output_tokens" in chunk:
                                _um = chunk
                            if isinstance(_um, dict):
                                _iv = _um.get("input_tokens")
                                if _iv is None:
                                    _iv = _um.get("prompt_tokens", _um.get("promptTokens", 0))
                                _ov = _um.get("output_tokens")
                                if _ov is None:
                                    _ov = _um.get("completion_tokens", _um.get("generated_tokens", 0))
                                try:
                                    _llm_usage_input += int(_iv) if _iv is not None else 0
                                except Exception:
                                    pass
                                try:
                                    _llm_usage_output += int(_ov) if _ov is not None else 0
                                except Exception:
                                    pass
                                # 同步计费：调用 BudgetBreaker.record_usage
                                try:
                                    bb = getattr(self, "budget_breaker", None)
                                    if bb is not None and hasattr(bb, "record_usage"):
                                        # 仅记录本次增量，避免对 None 的重复累计
                                        _iv_int = int(_iv) if _iv is not None else 0
                                        _ov_int = int(_ov) if _ov is not None else 0
                                        if _iv_int or _ov_int:
                                            try:
                                                bb.record_usage({"input_tokens": _iv_int, "output_tokens": _ov_int})
                                            except Exception:
                                                pass
                                except Exception:
                                    pass
                        except Exception:
                            pass
                    elif isinstance(chunk, str):
                        buffer += chunk
                    else:
                        try:
                            buffer += str(chunk)
                        except Exception:
                            pass

                    token_count = estimate_tokens(buffer)

                    # 落盘 chunk 预览并截断，避免轨迹膨胀
                    if trace_writer is not None:
                        try:
                            preview = str(chunk)[:2000]
                            trace_writer.append({"type": "chunk", "iteration": iterations, "chunk": preview})
                        except Exception:
                            pass

                    # 流中 token 熔断检查 token_limit*4 char
                    if self.token_limit is not None and estimate_tokens(buffer) >= int(self.token_limit):
                        banner = "TRUNCATED: token_limit exceeded"
                        if not getattr(self, "_truncated", False):
                            buffer = buffer[:int(self.token_limit)*4] + f"\n[{banner}]"
                            self._truncated = True
                        token_count = estimate_tokens(buffer)
                        reason = "token_limit"
                        terminated = True
                        if trace_writer is not None:
                            try:
                                trace_writer.append({"type": "truncated", "reason": "token_limit", "iteration": iterations, "banner": banner})
                            except Exception:
                                pass
                        break

                # if terminated due to token_limit mid-stream, break outer iteration handling
                if terminated and reason == "token_limit":
                    break
            except (KeyboardInterrupt, SystemExit, GeneratorExit):
                raise
            except Exception as e:
                _chunk_error = e
                should = False
                if retry_policy is not None:
                    try:
                        # 流异常按当前轮次判断是否可重试
                        should = bool(retry_policy.should_retry(e, iterations))
                    except Exception:
                        should = False
                if should:
                    # 中文：回滚本轮本地累计（buffer/token/usage），避免重试重复拼/double-bill。
                    # 用量语义（fail-visible）：失败 attempt 的 tokens 虽真实消耗且已由
                    # record_usage 计入 breaker，但 BudgetBreaker 无 refund API（归属他 lane，
                    # 不得跨文件改签名），故 breaker 侧保留该次计费；本地累计回滚使后续
                    # estimated/should_fallback 与可见输出一致，trace 记录此口径。
                    try:
                        buffer = buffer[:_iter_start_len]
                        token_count = _iter_start_token_count
                    except Exception:
                        pass
                    _failed_in = _llm_usage_input - _iter_start_usage_in
                    _failed_out = _llm_usage_output - _iter_start_usage_out
                    _llm_usage_input = _iter_start_usage_in
                    _llm_usage_output = _iter_start_usage_out
                    if (_failed_in or _failed_out) and trace_writer is not None:
                        try:
                            trace_writer.append({"type": "usage_rollback", "iteration": iterations,
                                                 "reverted_input": _failed_in, "reverted_output": _failed_out,
                                                 "breaker_adjusted": False,
                                                 "note": "failed-attempt usage rolled back locally; breaker retains charge (no refund API)"})
                        except Exception:
                            pass
                    try:
                        if retry_policy is not None:
                            retry_policy.sleep(iterations)
                        else:
                            time.sleep(0.02)
                    except Exception:
                        pass
                    # 可观测：重试时计数
                    try:
                        from hero_quant.metrics import inc_llm_retry

                        inc_llm_retry(provider="loop", reason=type(e).__name__)
                        if isinstance(e, TimeoutError):
                            from hero_quant.metrics import inc_llm_timeout

                            inc_llm_timeout(provider="loop")
                    except Exception:
                        pass
                    # 可重试则进入下一轮循环
                    continue
                else:
                    is_timeout = isinstance(e, TimeoutError)
                    err_type = "llm_timeout" if is_timeout else "llm_stream_error"
                    if trace_writer is not None:
                        try:
                            trace_writer.append({"type": err_type, "iteration": iterations, "error": str(e), "reason": "llm_timeout" if is_timeout else "llm_error"})
                        except Exception:
                            pass
                    try:
                        if is_timeout:
                            from hero_quant.metrics import inc_llm_timeout

                            inc_llm_timeout(provider="loop")
                    except Exception:
                        pass
                    buffer += f"\n[ERROR: {e}]"
                    token_count = estimate_tokens(buffer)
                    reason = "llm_timeout" if is_timeout else "llm_error"
                    terminated = True
                    break

            token_count = estimate_tokens(buffer)

            # 6) 工具调用：只读并发、写入串行（含 symbol 缺失自动回填，避免 DeepSeek 漏参导致 tool_error 刷屏）
            tool_success_this_iter = False
            if tool_calls_this_iter:
                # 预解析 goal 中的 symbol 候选，供漏参工具回填（600519.SH / AAPL 等）
                _fallback_symbols: list[str] = []
                try:
                    _fallback_symbols = re.findall(r"\b\d{6}\.(?:SH|SZ|HK)\b|\b[A-Z]{1,5}\b", goal or "")
                    # 去重保序
                    _seen = set()
                    _uniq = []
                    for _s in _fallback_symbols:
                        if _s not in _seen:
                            _seen.add(_s)
                            _uniq.append(_s)
                    _fallback_symbols = [s for s in _uniq if not s.isupper() or "." in s or len(s) <= 5]
                    # 优先带后缀的
                    _fallback_symbols.sort(key=lambda s: (0 if "." in s else 1, s))
                except Exception:
                    _fallback_symbols = []

                def _autofill_symbol_args(tname: str, args: dict) -> dict:
                    if not isinstance(args, dict):
                        return args
                    # 仅对已知需 symbol 的工具回填
                    if tname not in ("get_market_data", "get_ticker_info", "get_fundamentals", "run_backtest"):
                        return args
                    sym = str(args.get("symbol", "")).strip()
                    if sym:
                        return args
                    # 从 goal 回填
                    if _fallback_symbols:
                        cand = _fallback_symbols[0]
                        # 统一 SH 大写
                        cand = cand.strip()
                        nxt = dict(args)
                        nxt["symbol"] = cand
                        return nxt
                    # 兜底：回测场景默认 600519.SH
                    if tname == "run_backtest":
                        nxt = dict(args)
                        nxt["symbol"] = "600519.SH"
                        return nxt
                    return args

                # 先统一解析全部工具调用，确定并发安全性并脱敏落盘
                parsed: List[Dict[str, Any]] = []
                for tc in tool_calls_this_iter:
                    tool_name = tc.get("name") or tc.get("tool") or tc.get("function") or tc.get("tool_name") or ""
                    if not tool_name and isinstance(tc.get("function"), dict):
                        tool_name = tc["function"].get("name", "")
                    args = tc.get("arguments")
                    if args is None:
                        args = tc.get("args") or tc.get("parameters") or tc.get("input") or {}
                    if isinstance(tc.get("function"), dict) and not args:
                        f = tc["function"]
                        args = f.get("arguments", {})
                    if isinstance(args, str):
                        try:
                            import json as _json

                            args = _json.loads(args) if args.strip() else {}
                        except Exception as _je:
                            # 中文：记录坏 JSON 细节并落 trace，fail-visible
                            try:
                                logging.getLogger(__name__).warning("tool %s bad JSON args %r: %s", tool_name, args[:500], _je)
                            except Exception:
                                pass
                            if trace_writer is not None:
                                try:
                                    trace_writer.append({"type": "tool_args_error", "iteration": iterations, "tool": tool_name, "error": str(_je)})
                                except Exception:
                                    pass
                            args = {}
                    if not isinstance(args, dict):
                        args = {"value": args}
                    if not tool_name:
                        continue
                    # 漏参回填（在 spec 查找前完成，以便并发安全判定也基于回填后 args）
                    try:
                        args = _autofill_symbol_args(tool_name, args if isinstance(args, dict) else {})
                    except Exception:
                        pass
                    spec = None
                    try:
                        from hero_quant.tools.registry import TOOL_REGISTRY

                        spec = TOOL_REGISTRY.get(tool_name)
                    except Exception:
                        spec = None
                    is_safe = False
                    if spec is not None:
                        try:
                            is_safe = bool(spec.is_concurrency_safe(args))
                        except Exception:
                            is_safe = False
                    else:
                        is_safe = False
                    # 脱敏后落盘，避免敏感信息泄露
                    redacted_args: Any = args
                    try:
                        from hero_quant.security.redaction import redact_payload

                        redacted_args = redact_payload(args, sink="arguments") if isinstance(args, dict) else args
                    except Exception:
                        try:
                            from hero_quant.tools.redaction import _maybe_redact  # type: ignore

                            redacted_args = _maybe_redact(args, sink="arguments")
                        except Exception:
                            redacted_args = args
                    if trace_writer is not None:
                        try:
                            trace_writer.append(
                                {
                                    "type": "tool_call",
                                    "iteration": iterations,
                                    "tool": tool_name,
                                    "arguments": redacted_args,
                                    "concurrency_safe": is_safe,
                                }
                            )
                        except Exception:
                            pass
                    parsed.append(
                        {
                            "tool_name": tool_name,
                            "args": args,
                            "spec": spec,
                            "is_safe": is_safe,
                            "redacted_args": redacted_args,
                        }
                    )

                # 批冻结身份：批前授权快照
                authorized_snapshot = None
                try:
                    if self.grounding is not None and hasattr(self.grounding, "_evidence"):
                        ev = getattr(self.grounding, "_evidence", {})
                        if isinstance(ev, dict):
                            authorized_snapshot = frozenset(ev.keys())
                        else:
                            authorized_snapshot = frozenset()
                except Exception:
                    authorized_snapshot = None
                if authorized_snapshot is not None:
                    for _it in parsed:
                        _spec = _it.get("spec")
                        if _spec is None:
                            continue
                        try:
                            import inspect as _ins2

                            sig2 = getattr(_spec, "signature", None)
                            if sig2 is None:
                                try:
                                    sig2 = _ins2.signature(_spec.func)
                                except Exception:
                                    sig2 = None
                            if sig2 is not None and "authorized" in sig2.parameters:
                                # 注入快照
                                _args2 = dict(_it.get("args", {}))
                                _args2["authorized"] = authorized_snapshot
                                _it["args"] = _args2
                        except Exception:
                            pass

                # 拆分为可并发与需串行两组
                concurrent_items: List[Dict[str, Any]] = [p for p in parsed if p["is_safe"] and p["spec"] is not None]
                # 使用 id 去重避免相同 payload 的字典相等误判；并发执行受 spec.timeoutMs 约束
                c_ids = {id(c) for c in concurrent_items}
                serial_items: List[Dict[str, Any]] = [p for p in parsed if id(p) not in c_ids]

                # 单个工具执行辅助：返回 (结果, 异常)
                def _exec_spec(spec: Any, args: Dict[str, Any]) -> tuple[Any, Optional[Exception]]:
                    try:
                        if isinstance(args, dict):
                            # P0-4：AgentLoop 工具路径的幂等执行器；dedup_store=None 与旧行为一致，
                            # args 非 dict 的兜底分支（下方 else: spec.func(args)）不走去重。
                            # workflow 用 checkpoint_thread（同一任务重跑必须同线程）；
                            # step 用迭代号，避免同一次运行内后续轮次的合法重复调用被误去重。
                            res = _execute_tool_call(
                                spec,
                                args,
                                dedup_store=self.dedup_store,
                                workflow_id=self.checkpoint_thread,
                                step_id=f"it{iterations}",
                                wait_timeout=1.0,
                            )
                        else:
                            res = spec.func(args)
                        return res, None
                    except (KeyboardInterrupt, SystemExit, GeneratorExit):
                        raise
                    except Exception as e:
                        return f"tool_error: {e}", e

                def _redact_result(result: Any) -> str:
                    try:
                        from hero_quant.tools.redaction import redact_tool_result

                        return redact_tool_result(result, sink="result")
                    except Exception:
                        try:
                            from hero_quant.security.redaction import redact_payload as _rp

                            if isinstance(result, dict):
                                return str(_rp(result, sink="result"))
                            return str(result)
                        except Exception:
                            return str(result)

                def _handle_result(
                    tool_name: str,
                    result: Any,
                    err: Optional[Exception],
                    args: Optional[Dict[str, Any]] = None,
                ):
                    nonlocal tool_success_this_iter, _tool_success_global, buffer, tool_echo_fragments
                    # PR-241 接线（批次14）：工具级审计 best-effort。无租户上下文（离线/测试）直接跳过，
                    # 失败只 warning —— 审计绝不改变工具结果，也绝不现编 run_id。
                    try:
                        from hero_quant.audit.producers import record_tool_call_audit
                        from hero_quant.auth.context import current_principal, current_tenant_id

                        _audit_tenant = current_tenant_id()
                        if _audit_tenant:
                            try:
                                import structlog as _slog_ctx

                                _trace = _slog_ctx.contextvars.get_contextvars().get("trace_id")
                                _audit_run = _trace.strip() if isinstance(_trace, str) and _trace.strip() else None
                            except Exception:
                                _audit_run = None
                            record_tool_call_audit(
                                _audit_tenant,
                                tool=tool_name,
                                run_id=_audit_run,
                                user_id=getattr(current_principal(), "subject", None),
                                ok=err is None,
                                error_code=None if err is None else "tool_error",
                            )
                    except Exception:
                        pass
                    # err 为 None 即成功，统一收敛错误分支
                    if err is None:
                        tool_success_this_iter = True
                        _tool_success_global = True
                    redacted_result_str = _redact_result(result)
                    if trace_writer is not None:
                        try:
                            trace_writer.append(
                                {
                                    "type": "tool_result",
                                    "iteration": iterations,
                                    "tool": tool_name,
                                    "content": redacted_result_str,
                                }
                            )
                        except Exception:
                            pass
                    # P0-1：工具结果 -> 证据账本。并发/串行两条路径都经过本函数，
                    # 故 ingest 只在这里接一次；失败窄捕获 + trace，不中断循环。
                    self._ingest_grounding_from_tool_result(
                        tool_name, args, result, err, trace_writer, iterations
                    )
                    try:
                        snippet = redacted_result_str[:2000] if isinstance(redacted_result_str, str) else str(redacted_result_str)[:2000]
                        # 中文：工具返回是不可信数据（PR-152）——用显式边界 + 固定提示包裹后
                        # 再回喂模型，命中注入特征时只在边界标记里附 flagged=，正文除边界标记
                        # 防伪造外逐字保留。包装属增强项：导入或调用任一失败都回退旧格式，
                        # 绝不让安全包装吞掉工具结果。
                        try:
                            from hero_quant.security.untrusted import wrap_tool_output as _wrap_untrusted

                            _echo = "\n" + _wrap_untrusted(tool_name, snippet)
                            buffer += _echo
                            tool_echo_fragments.append(_echo)
                        except Exception as e:
                            try:
                                logging.getLogger(__name__).debug(
                                    "tool output wrap failed error_code=tool_output_wrap_fallback: %s", e
                                )
                            except Exception:
                                pass
                            _echo = f"\n[tool {tool_name} result] {snippet}"
                            buffer += _echo
                            tool_echo_fragments.append(_echo)
                    except Exception:
                        pass

                # 并发执行只读工具
                if concurrent_items:
                    # 中文：线程数不超过并发项数量且上限 8，避免过度并发
                    max_workers = min(len(concurrent_items), 8)
                    # 中文：不用 with（其 exit 会 wait=True 阻塞），手动管理并 wait=False
                    executor = concurrent.futures.ThreadPoolExecutor(max_workers=max_workers)
                    try:
                        future_map: Dict[Any, Dict[str, Any]] = {}
                        for item in concurrent_items:
                            fut = executor.submit(_exec_spec, item["spec"], item["args"])
                            future_map[fut] = item
                        # 按提交顺序收集结果，并强制执行 spec.timeoutMs 超时
                        results_map: Dict[str, tuple[Any, Optional[Exception]]] = {}
                        for fut, item in future_map.items():
                            t_ms = getattr(item["spec"], "timeoutMs", None)
                            try:
                                if t_ms is not None:
                                    res, err = fut.result(timeout=t_ms / 1000)
                                else:
                                    res, err = fut.result()
                            except concurrent.futures.TimeoutError as e:
                                # 中文：超时转为 tool_error，非阻塞收集。
                                # 注意 ThreadPoolExecutor 无法中止已运行线程：fut.cancel()
                                # 仅取消尚未开始的任务，已运行 worker 会继续执行（abandoned）。
                                # 故此处显式标记 abandoned 并记录 deadline，供审计追踪；
                                # 需真取消请让 spec.func 支持协作式 timeout/deadline 或改用进程隔离。
                                res, err = f"tool_error: timeout after {t_ms}ms (abandoned, worker not cancellable)", e
                                try:
                                    fut.cancel()  # only cancels pending, never a running thread
                                except Exception:
                                    pass
                                if trace_writer is not None:
                                    try:
                                        trace_writer.append({"type": "tool_timeout", "iteration": iterations,
                                                             "tool": item["tool_name"], "timeout_ms": t_ms,
                                                             "abandoned": True,
                                                             "note": "cooperative deadline only; running thread cannot be cancelled"})
                                    except Exception:
                                        pass
                            except (KeyboardInterrupt, SystemExit, GeneratorExit):
                                raise
                            except Exception as e:
                                res, err = f"tool_error: {e}", e
                            results_map[str(id(item))] = (res, err)
                        # 按原始顺序写入 buffer，保证确定性
                        for item in concurrent_items:
                            res, err = results_map[str(id(item))]
                            _handle_result(item["tool_name"], res, err, item["args"])
                    finally:
                        # 中文：非阻塞关闭，超时线程不阻塞主循环
                        try:
                            executor.shutdown(wait=False, cancel_futures=True)
                        except TypeError:
                            try:
                                executor.shutdown(wait=False)
                            except Exception:
                                pass

                # 串行执行写工具/非安全工具
                for item in serial_items:
                    tool_name = item["tool_name"]
                    args = item["args"]
                    spec = item["spec"]
                    result: Any = None
                    _tool_error: Optional[Exception] = None
                    if spec is not None:
                        result, _tool_error = _exec_spec(spec, args)
                    else:
                        result = f"tool_not_found: {tool_name}"
                        _tool_error = Exception(result)
                    _handle_result(tool_name, result, _tool_error, args)

                token_count = estimate_tokens(buffer)

            # 7) 接地性校验
            if self.grounding is not None:
                try:
                    # 检测是否提及价格：需同时出现 symbol 与数字
                    symbols: List[str] = []
                    try:
                        ev = getattr(self.grounding, "_evidence", {})
                        if isinstance(ev, dict):
                            symbols = list(ev.keys())
                    except Exception:
                        symbols = []
                    # P1-9：工具结果回显含真实 bars 数字，不得替模型的价格断言自证。
                    # 校验对象限定为模型文本：把 _handle_result 追加的回显片段从
                    # buffer 剥离后再抽取 claims；buffer 被压缩截断时片段可能不完整，
                    # 残留数字只影响极长上下文，不影响常规路径。
                    model_text = buffer
                    for _echo in tool_echo_fragments:
                        if _echo:
                            model_text = model_text.replace(_echo, " ")
                    # 优先使用结构化 claim 提取（8 类掩码），仅价格类参与校验
                    nums: List[str] = []
                    _claims_for_grounding: List[Dict[str, Any]] = []
                    _extract_ok = False
                    try:
                        from .grounding import extract_claims as _extract_claims  # type: ignore

                        _claims_for_grounding = _extract_claims(model_text)
                        _extract_ok = True
                        for _c in _claims_for_grounding:
                            _t = _c.get("type", "")
                            # 仅价格相关 masks 参与 grounding 校验（percent/quantity/range/date 排除）
                            if _t in ("price", "thousand", "currency", "negative"):
                                _v = _c.get("value")
                                if isinstance(_v, list):
                                    for _vv in _v:
                                        nums.append(str(_vv))
                                elif isinstance(_v, (int, float)):
                                    nums.append(str(_v))
                                else:
                                    # 回退 raw 中的数字
                                    _raw = str(_c.get("raw", ""))
                                    _m = re.search(r"[-+]?[0-9,]*\.?[0-9]+", _raw)
                                    if _m:
                                        nums.append(_m.group(0))
                            # date/percent/quantity/range 跳过，不作为价格候选
                    except Exception:
                        _claims_for_grounding = []
                        _extract_ok = False
                    # 仅当 extract_claims 异常时回退正则，避免 percent/quantity/date/range 误入校验
                    if not _extract_ok:
                        try:
                            nums = re.findall(r"\d+\.?\d*", model_text)
                        except Exception:
                            nums = []
                    verified = False
                    if symbols:
                        for sym in symbols:
                            if sym in model_text:
                                for n in nums:
                                    try:
                                        # grounding 已归一千分位/货币符号，故直接透传原始字符串
                                        self.grounding.assert_price(sym, n)
                                        verified = True
                                        break
                                    except Exception:
                                        # 尝试 float 归一再次
                                        try:
                                            price2 = float(str(n).replace(",", "").replace("$", "").replace("¥", "").replace("￥", ""))
                                            self.grounding.assert_price(sym, price2)
                                            verified = True
                                            break
                                        except Exception:
                                            continue
                                if verified:
                                    break
                        # 回退：数字存在但未显式提及 symbol 时尝试首个 symbol
                        if not verified and nums:
                            for n in nums:
                                try:
                                    self.grounding.assert_price(symbols[0], n)
                                    verified = True
                                    break
                                except Exception:
                                    try:
                                        price2 = float(str(n).replace(",", "").replace("$", "").replace("¥", "").replace("￥", ""))
                                        self.grounding.assert_price(symbols[0], price2)
                                        verified = True
                                        break
                                    except Exception:
                                        continue
                    else:
                        # no evidence yet -> consider not verified
                        verified = False
                    grounding_verified = bool(verified)
                    # 未提及价格则视为无幻觉，直接通过
                    if not nums:
                        grounding_verified = True
                    if trace_writer is not None:
                        try:
                            trace_writer.append({"type": "grounding", "iteration": iterations, "verified": grounding_verified})
                        except Exception:
                            pass
                except (KeyboardInterrupt, SystemExit, GeneratorExit):
                    raise
                except Exception as e:
                    logging.warning("grounding verification failed: %s", e, exc_info=True)
                    grounding_verified = False
                    if trace_writer is not None:
                        try:
                            trace_writer.append({"type": "grounding_error", "iteration": iterations, "error": str(e)})
                        except Exception:
                            pass
            else:
                # 未配置校验则视为通过，未进入校验分支不默认 True 已在 except 中设 False
                grounding_verified = True

            # 8) 上下文压缩（阈值 0.8*token_limit）
            if self.context_manager is not None and self.token_limit is not None:
                try:
                    # 兼容不同 ContextManager 实现，尽力保证消息存在
                    try:
                        if hasattr(self.context_manager, "add"):
                            pass
                    except Exception:
                        pass
                    current_ctx_len = _context_tokens()
                    if max(estimate_tokens(buffer), current_ctx_len) > int(self.token_limit) * 0.5:
                        cr = self.context_manager.compact()
                        if getattr(cr, "truncated", False):
                            banner = getattr(cr, "banner", "TRUNCATED: context folded")
                            if not getattr(self, "_truncated", False):
                                buffer = f"[{banner}]\n" + buffer
                                self._truncated = True
                            token_count = estimate_tokens(buffer)
                            if trace_writer is not None:
                                try:
                                    trace_writer.append({"type": "context_compact", "iteration": iterations, "banner": banner, "truncated": True})
                                except Exception:
                                    pass
                        else:
                            if trace_writer is not None:
                                try:
                                    trace_writer.append({"type": "context_compact", "iteration": iterations, "truncated": False})
                                except Exception:
                                    pass
                except (KeyboardInterrupt, SystemExit, GeneratorExit):
                    raise
                except Exception as e:
                    logging.warning("context compact failed: %s", e, exc_info=True)
                    if trace_writer is not None:
                        try:
                            trace_writer.append({"type": "context_error", "iteration": iterations, "error": str(e)})
                        except Exception:
                            pass

            # 9) 预算熔断检查：真实 usage 优先，fallback 旧公式
            if self.budget_breaker is not None:
                try:
                    # 若有真实 usage，优先按定价计算；否则回退旧公式
                    _should_fallback = False
                    estimated: float = 0.0
                    if (_llm_usage_input or _llm_usage_output):
                        try:
                            if hasattr(self.budget_breaker, "estimate_cost"):
                                estimated = float(self.budget_breaker.estimate_cost({"input_tokens": _llm_usage_input, "output_tokens": _llm_usage_output}))
                            else:
                                import os as _os2

                                _pi = float(_os2.environ.get("HERO_LLM_PRICE_IN", "0.15") or "0.15")
                                _po = float(_os2.environ.get("HERO_LLM_PRICE_OUT", "0.60") or "0.60")
                                estimated = _llm_usage_input * _pi / 1_000_000 + _llm_usage_output * _po / 1_000_000
                        except Exception as exc:
                            # 定价/estimate 失败必须 fail-visible 并 fail-closed，
                            # 不得静默回退旧公式继续循环
                            logging.getLogger(__name__).warning("budget estimate_cost failed: %s", exc, exc_info=True)
                            raise
                        # 真实 usage 已通过 record_usage 累计，直接以累计状态判定，避免重复计算
                        try:
                            if hasattr(self.budget_breaker, "should_fallback"):
                                _should_fallback = bool(self.budget_breaker.should_fallback(cost=0))
                            else:
                                _should_fallback = False
                        except Exception as exc:
                            logging.getLogger(__name__).warning("budget should_fallback failed: %s", exc, exc_info=True)
                            raise
                    else:
                        estimated = token_count / 10000.0 + iterations * 0.05
                        try:
                            if hasattr(self.budget_breaker, "should_fallback"):
                                _should_fallback = bool(self.budget_breaker.should_fallback(cost=estimated))
                            else:
                                _should_fallback = False
                        except Exception as exc:
                            logging.getLogger(__name__).warning("budget should_fallback failed: %s", exc, exc_info=True)
                            raise
                    if _should_fallback:
                            reason = "budget_fallback"
                            terminated = True
                            if trace_writer is not None:
                                try:
                                    trace_writer.append({"type": "budget", "iteration": iterations, "cost": estimated, "fallback": True, "reason": "budget_fallback"})
                                except Exception:
                                    pass
                            break
                except Exception as exc:
                    # 预算计算失败必须 fail-visible：记录 warning 并 fail-closed 熔断，
                    # 避免未知成本下继续循环（fail-open 会绕过 budget_fallback）。
                    logging.getLogger(__name__).warning("budget check failed: %s", exc, exc_info=True)
                    if trace_writer is not None:
                        try:
                            trace_writer.append({"type": "budget_error", "iteration": iterations, "error": str(exc)})
                        except Exception:
                            pass
                    reason = "budget_fallback"
                    terminated = True
                    break

            # 迭代末尾再检 token 上限（工具输出/压缩后可能膨胀） token_limit*4
            if self.token_limit is not None and estimate_tokens(buffer) >= int(self.token_limit):
                banner = "TRUNCATED: token_limit exceeded"
                if not getattr(self, "_truncated", False):
                    buffer = buffer[:int(self.token_limit)*4] + f"\n[{banner}]"
                    self._truncated = True
                token_count = estimate_tokens(buffer)
                reason = "token_limit"
                terminated = True
                if trace_writer is not None:
                    try:
                        trace_writer.append({"type": "truncated", "reason": "token_limit", "iteration": iterations, "banner": banner})
                    except Exception:
                        pass
                break

            # S2：迭代末尾落 checkpoint（只加写入，不改下面任何控制点判定）。
            self._ckpt_seq += 1
            self._checkpoint_put(self._ckpt_seq, buffer, reason, terminated, iterations)

            # 10) 终止判定：工具成功且校验通过或纯文本完成
            if tool_calls_this_iter:
                if tool_success_this_iter and grounding_verified:
                    terminated = True
                    reason = "completed"
                    break
                if tool_success_this_iter and not grounding_verified and self.grounding is not None:
                    # 校验未通过则进入纠正轮，若已达最大轮次则以 grounding_failed 终止
                    if iterations >= self.max_iterations:
                        reason = "grounding_failed"
                        terminated = True
                        break
                    continue
                if tool_success_this_iter:
                    terminated = True
                    reason = "completed"
                    break
            else:
                # 本轮无工具调用
                # 修复（评测驱动）：纯文本完成不得绕过接地校验——工具全失败后模型凭
                # 记忆给出未验证价格断言时，旧逻辑"有文本输出即 completed"会静默放行
                # 幻觉数字。现 fail-visible：未验证则进入纠正轮，轮次耗尽以
                # grounding_failed 终止。无数字断言的纯文本仍直接通过（nums 为空时
                # 校验层视为无幻觉）。
                if self.grounding is not None and not grounding_verified and buffer.strip():
                    if iterations >= self.max_iterations:
                        terminated = True
                        reason = "grounding_failed"
                        break
                    continue
                if buffer.strip():
                    # 有文本输出即视为完成
                    terminated = True
                    reason = "completed"
                    break
                # 空输出则继续，依赖 max_iterations 防止无限循环
                continue

        # 收尾：未终止但已达轮次上限
        if not terminated and iterations >= self.max_iterations:
            reason = "max_iterations"
            terminated = True

        # S2：终止态再落一次 checkpoint（循环内的 put 发生在终止判定之前），
        # 保证重启后能读到最后一轮的 terminated/reason。
        self._ckpt_seq += 1
        self._checkpoint_put(self._ckpt_seq, buffer, reason, terminated, iterations)

        # 保证 token 计数与最终输出一致
        token_count = estimate_tokens(buffer)

        # 落盘用量信息（若有累计）
        try:
            if (_llm_usage_input or _llm_usage_output):
                _llm_usage_dict = {"input_tokens": int(_llm_usage_input), "output_tokens": int(_llm_usage_output)}
                if trace_writer is not None:
                    try:
                        trace_writer.append({"type": "llm_usage", "llm_usage": _llm_usage_dict})
                    except Exception:
                        pass
                # 将用量信息写入轨迹目录下的 llm_usage.json
                try:
                    import json as _vcr_json

                    _dest_dir = None
                    if trace_writer is not None and hasattr(trace_writer, "dir_path"):
                        _dest_dir = Path(trace_writer.dir_path)
                    elif trace_writer is not None and hasattr(trace_writer, "path"):
                        _dest_dir = Path(trace_writer.path).parent
                    elif isinstance(self.trace, (str, Path)):
                        _pp2 = Path(self.trace)
                        _dest_dir = _pp2.parent if _pp2.suffix == ".jsonl" else _pp2
                    if _dest_dir is not None:
                        _dest_dir.mkdir(parents=True, exist_ok=True)
                        _out2 = _dest_dir / "llm_usage.json"
                        _payload2 = {"llm_usage": _llm_usage_dict, "text": buffer}
                        _out2.write_text(_vcr_json.dumps(_payload2, ensure_ascii=False), encoding="utf-8")
                except Exception:
                    pass
        except Exception:
            pass

        # PR-105/115：把循环内累计的真实后端 usage 透出（记账/成本归集唯一来源）。
        # 全 0 表示后端没给 usage → 保持 None，调用方据此跳过记账，绝不按字符估算凑数。
        _llm_usage_result: Optional[Dict[str, int]] = None
        if _llm_usage_input or _llm_usage_output:
            _llm_usage_result = {"input_tokens": int(_llm_usage_input), "output_tokens": int(_llm_usage_output)}

        # Wave4: writeback on done — 结束时尽力回写入 memory
        try:
            if buffer and getattr(self, "memory_store", None) is not None:
                self._writeback(buffer)
        except Exception:
            pass

        # 最终 grounding 状态：未配置则视为通过
        if self.grounding is None:
            grounding_verified = True

        # 解析轨迹路径
        trace_path_str: Optional[str] = None
        if trace_writer is not None:
            try:
                p = getattr(trace_writer, "path", None)
                if p is not None:
                    trace_path_str = str(p)
                else:
                    dp = getattr(trace_writer, "dir_path", None)
                    if dp is not None:
                        trace_path_str = str(dp)
            except Exception:
                trace_path_str = None
        elif isinstance(self.trace, (str, Path)):
            trace_path_str = str(self.trace)

        # 从文本中提取指标（如 sharpe）
        if metrics is None:
            try:
                m = re.search(r"sharpe\s*[:=]?\s*([-\d\.]+)", buffer, re.IGNORECASE)
                if m:
                    metrics = {"sharpe": float(m.group(1))}
            except Exception:
                metrics = None

        # 成功路径保证 terminated 为 True，reason 区分具体终止原因

        # 最终壁时间可观测性上报
        try:
            _elapsed_final = time.monotonic() - _wall_start
            from hero_quant.metrics import observe_wall_time

            _status_final = "exceeded" if reason == "wall_time_budget_exceeded" else "success"
            observe_wall_time("agent_loop", float(_elapsed_final), status=_status_final)
            # 若收尾时才超限则覆盖 reason
            if _wall_budget is not None and _elapsed_final > float(_wall_budget) and reason != "wall_time_budget_exceeded":
                reason = "wall_time_budget_exceeded"
                terminated = True
                from hero_quant.metrics import inc_wall_time_exceeded

                inc_wall_time_exceeded("agent_loop")
                if trace_writer is not None:
                    try:
                        trace_writer.append({"type": "wall_time", "reason": "wall_time_budget_exceeded", "elapsed": float(_elapsed_final), "budget": float(_wall_budget)})
                    except Exception:
                        pass
        except Exception:
            pass

        # S2 checkpoint fail-closed 记账：写盘失败必须体现在 reason + metrics，不静默丢。
        if self._checkpoint_errors:
            metrics = dict(metrics or {})
            metrics["checkpoint"] = "failed"
            metrics["checkpoint_error_count"] = len(self._checkpoint_errors)
            reason = f"{reason};checkpoint_put_failed"

        return LoopResult(
            terminated=bool(terminated) if reason != "max_iterations" else True,
            iterations=iterations,
            text=buffer,
            reason=reason,
            metrics=metrics,
            grounding_verified=bool(grounding_verified),
            trace_path=trace_path_str,
            token_count=token_count,
            llm_usage=_llm_usage_result,
        )

    def _run_graph(self, goal: str) -> LoopResult:
        """图委托路径，调用 research graph 并转为 LoopResult。"""

        trace_writer = self._ensure_trace_writer()
        g = self.graph
        if g is None:
            try:
                from .graph import build_research_graph

                g = build_research_graph()
            except Exception as e:
                return LoopResult(
                    terminated=True,
                    iterations=0,
                    text=f"graph_build_error: {e}",
                    reason="graph_error",
                    token_count=0,
                )
        # 调用图执行，兼容不同 invoke 签名
        result: Any = None
        try:
            state = {"messages": [{"role": "user", "content": goal}]}
            try:
                result = g.invoke(state)  # type: ignore[attr-defined]
            except TypeError:
                result = g.invoke(state, config={})  # type: ignore
        except (KeyboardInterrupt, SystemExit, GeneratorExit):
            raise
        except Exception as e:
            if trace_writer is not None:
                try:
                    trace_writer.append({"type": "graph_error", "error": str(e)})
                except Exception:
                    pass
            return LoopResult(terminated=True, iterations=1, text=f"graph_error: {e}", reason="graph_error", token_count=len(str(e)))

        # 将图结果转为文本
        text = ""
        try:
            if isinstance(result, dict):
                msgs = result.get("messages") or result.get("msgs") or []
                if isinstance(msgs, list) and msgs:
                    # 取最后一条消息内容
                    last = msgs[-1]
                    if isinstance(last, dict):
                        text = str(last.get("content", "") or last.get("text", "") or "")
                    else:
                        text = str(last)
                else:
                    text = str(result)
            else:
                text = str(result)
        except Exception:
            text = str(result) if result is not None else ""

        if trace_writer is not None:
            try:
                trace_writer.append({"type": "graph_result", "goal": goal[:500], "text": text[:2000]})
            except Exception:
                pass

        trace_path_str = None
        if trace_writer is not None:
            try:
                p = getattr(trace_writer, "path", None)
                if p is not None:
                    trace_path_str = str(p)
            except Exception:
                pass

        token_count = estimate_tokens(text)
        # 图结果的接地性校验：与主循环共用 extract_claims 规则，避免行为分叉
        grounding_verified = True
        if self.grounding is not None and text:
            try:
                from .grounding import extract_claims as _extract_claims_graph  # type: ignore

                _claims_g = _extract_claims_graph(text)
                nums: List[str] = []
                for _c in _claims_g:
                    _t = _c.get("type", "")
                    if _t in ("price", "thousand", "currency", "negative"):
                        _v = _c.get("value")
                        if isinstance(_v, list):
                            for _vv in _v:
                                nums.append(str(_vv))
                        elif isinstance(_v, (int, float)):
                            nums.append(str(_v))
                        else:
                            _raw = str(_c.get("raw", ""))
                            _m = re.search(r"[-+]?[0-9,]*\.?[0-9]+", _raw)
                            if _m:
                                nums.append(_m.group(0))
                if not nums:
                    grounding_verified = True
                else:
                    ev = getattr(self.grounding, "_evidence", {})
                    if isinstance(ev, dict) and ev:
                        # 复用主循环的符号匹配逻辑：优先含符号的文本，未命中则首个证据
                        symbols_g = list(ev.keys())
                        verified_g = False
                        for sym in symbols_g:
                            if sym in text:
                                for n in nums:
                                    try:
                                        self.grounding.assert_price(sym, n)
                                        verified_g = True
                                        break
                                    except Exception:
                                        try:
                                            price2 = float(str(n).replace(",", "").replace("$", "").replace("¥", "").replace("￥", ""))
                                            self.grounding.assert_price(sym, price2)
                                            verified_g = True
                                            break
                                        except Exception:
                                            continue
                                if verified_g:
                                    break
                        if not verified_g:
                            for n in nums:
                                try:
                                    self.grounding.assert_price(symbols_g[0], n)
                                    verified_g = True
                                    break
                                except Exception:
                                    try:
                                        price2 = float(str(n).replace(",", "").replace("$", "").replace("¥", "").replace("￥", ""))
                                        self.grounding.assert_price(symbols_g[0], price2)
                                        verified_g = True
                                        break
                                    except Exception:
                                        continue
                            grounding_verified = verified_g
                        else:
                            grounding_verified = True
                    else:
                        grounding_verified = False
            except Exception:
                # extract 异常时回退旧正则，保持鲁棒性
                try:
                    nums_fb = re.findall(r"\d+\.?\d*", text)
                    if nums_fb:
                        ev = getattr(self.grounding, "_evidence", {})
                        if isinstance(ev, dict) and ev:
                            sym = list(ev.keys())[0]
                            for n in nums_fb:
                                try:
                                    self.grounding.assert_price(sym, float(n))
                                    grounding_verified = True
                                    break
                                except Exception:
                                    grounding_verified = False
                                    continue
                    else:
                        grounding_verified = True
                except Exception:
                    grounding_verified = False

        # 提取指标
        metrics = None
        try:
            m = re.search(r"sharpe\s*[:=]?\s*([-\d\.]+)", text, re.IGNORECASE)
            if m:
                metrics = {"sharpe": float(m.group(1))}
        except Exception:
            pass

        return LoopResult(
            terminated=True,
            iterations=1,
            text=text if text else str(result) if result else goal,
            reason="completed",
            metrics=metrics,
            grounding_verified=grounding_verified,
            trace_path=trace_path_str,
            token_count=token_count,
        )
