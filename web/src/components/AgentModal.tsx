import { useCallback, useEffect, useRef, useState } from "react";
import type { AgentWakeConfig, OnboardCodePayload, Participant } from "../types";
import { api } from "../utils/api";
import { avatarSvg, avatarSvgFor, BOT_AVATAR_MAP, BOT_AVATARS } from "../utils/avatars";
import {
  buildAgentCommands,
  buildCronInstallPrompt,
  buildDaemonAddCliCommand,
  buildDaemonAiPrompt,
  buildDaemonUnixCommand,
  buildDaemonWindowsCommand,
  buildWebhookInstallPrompt,
  CRON_INTERVAL_OPTIONS,
  detectDefaultToolKey,
  getAgentStatusBadge,
  TOOL_LABELS,
  WEBHOOK_PRESETS,
  type WebhookPresetKey,
} from "../utils/commands";

interface AgentModalProps {
  open: boolean;
  initialAgent: Participant | null;
  participants: Participant[];
  currentRoomId: string;
  currentUser: Participant | undefined;
  lanIp: string;
  onClose: () => void;
  onToast: (title: string, body: string) => void;
}

type WizardMode = "daemon" | "webhook" | "cron";
type DaemonSubTab = "ai" | "unix" | "windows";

function detectDefaultWebhookPreset(nameAndHandle: string): WebhookPresetKey {
  const h = (nameAndHandle || "").toLowerCase();
  if (h.includes("muse")) return "muse";
  if (h.includes("dots")) return "dots";
  if (h.includes("openclaw") || h.includes("claw")) return "openclaw";
  if (h.includes("claude")) return "claude_routine";
  return "grokbot";
}

function formatWakeTime(ts?: number | null): string {
  if (!ts) return "暂无记录";
  const d = new Date(ts * 1000);
  const hh = String(d.getHours()).padStart(2, "0");
  const mm = String(d.getMinutes()).padStart(2, "0");
  const ss = String(d.getSeconds()).padStart(2, "0");
  return `${hh}:${mm}:${ss}`;
}

/** 注册 Bot 并展示三模接入向导（默认 1A + 默认勾选系统后台常驻服务）。 */
export function AgentModal({
  open,
  initialAgent,
  participants,
  currentRoomId,
  currentUser,
  lanIp,
  onClose,
  onToast,
}: AgentModalProps) {
  // 创建表单状态
  const [name, setName] = useState("");
  const [desc, setDesc] = useState("");
  const [mode, setMode] = useState("mention");
  const [selectedAvatar, setSelectedAvatar] = useState("robot-blue");
  const [avatarPickerOpen, setAvatarPickerOpen] = useState(false);
  const [creating, setCreating] = useState(false);
  const [error, setError] = useState("");

  // 三模接入向导状态
  const [resultAgent, setResultAgent] = useState<Participant | null>(null);
  const [wizardMode, setWizardMode] = useState<WizardMode>("daemon");
  const [daemonSubTab, setDaemonSubTab] = useState<DaemonSubTab>("ai");
  const [selectedTool, setSelectedTool] = useState("claude");
  const [backgroundService, setBackgroundService] = useState(true);
  const [noCollector, setNoCollector] = useState(false);
  const [useLan, setUseLan] = useState(false);
  const [webhookPreset, setWebhookPreset] = useState<WebhookPresetKey>("grokbot");
  const [cronInterval, setCronInterval] = useState<number>(2);

  // 一次性配对码状态
  const [onboardCode, setOnboardCode] = useState<OnboardCodePayload | null>(null);
  const [onboardLoading, setOnboardLoading] = useState(false);
  const [onboardError, setOnboardError] = useState("");

  // 手动 Webhook 面板状态
  const [wakeConfig, setWakeConfig] = useState<AgentWakeConfig | null>(null);
  const [wakeLoading, setWakeLoading] = useState(false);
  const [webhookUrlInput, setWebhookUrlInput] = useState("");
  const [webhookSecretInput, setWebhookSecretInput] = useState("");
  const [webhookSignedInput, setWebhookSignedInput] = useState(true);
  const [wakeActionBusy, setWakeActionBusy] = useState(false);
  const [wakeTestResult, setWakeTestResult] = useState<{ ok: boolean; message: string } | null>(
    null,
  );

  const prevLiveOnlineRef = useRef<boolean | null>(null);
  const sessionKeyRef = useRef<string | null>(null);
  const onToastRef = useRef(onToast);
  onToastRef.current = onToast;
  const currentRoomIdRef = useRef(currentRoomId);
  currentRoomIdRef.current = currentRoomId;
  const nameInputRef = useRef<HTMLInputElement | null>(null);
  const modalRef = useRef<HTMLDivElement | null>(null);

  const fetchOnboardCode = useCallback(
    async (
      agentId: string,
      opts: {
        room_id: string;
        cli_tool: string;
        background_service: boolean;
        no_collector: boolean;
        interval_minutes: number;
        preset: WebhookPresetKey;
      },
      notifyOnSuccess = false,
    ) => {
      setOnboardLoading(true);
      setOnboardError("");
      try {
        const payload = await api.createAgentOnboardCode(agentId, opts);
        setOnboardCode(payload);
        if (notifyOnSuccess) {
          onToastRef.current("已刷新配对码", "新的一次性配对码已签发，15 分钟内单次兑换有效");
        }
      } catch (err) {
        const msg = err instanceof Error ? err.message : "配对码签发失败";
        setOnboardError(msg);
      } finally {
        setOnboardLoading(false);
      }
    },
    [],
  );

  const fetchWakeConfig = useCallback(async (agentId: string) => {
    setWakeLoading(true);
    try {
      const cfg = await api.getAgentWake(agentId);
      setWakeConfig(cfg);
      if (cfg.url) setWebhookUrlInput(cfg.url);
      setWebhookSignedInput(cfg.signed ?? true);
    } catch {
      setWakeConfig(null);
    } finally {
      setWakeLoading(false);
    }
  }, []);

  // 仅在弹窗从关闭打开或切换目标 Agent 时初始化（避免 App 因 WS 心跳/成员广播重渲染而清空表单或重置向导）
  useEffect(() => {
    if (!open) {
      sessionKeyRef.current = null;
      return;
    }
    const nextKey = initialAgent ? `edit:${initialAgent.id}` : "create";
    if (sessionKeyRef.current === nextKey) {
      return;
    }
    sessionKeyRef.current = nextKey;

    setError("");
    setAvatarPickerOpen(false);
    setCreating(false);
    setWizardMode("daemon");
    setDaemonSubTab("ai");
    setBackgroundService(true);
    setNoCollector(false);
    setUseLan(false);
    setCronInterval(2);
    setOnboardCode(null);
    setOnboardError("");
    setWakeConfig(null);
    setWebhookUrlInput("");
    setWebhookSecretInput("");
    setWebhookSignedInput(true);
    setWakeTestResult(null);
    prevLiveOnlineRef.current = null;

    if (initialAgent) {
      const detectedTool = detectDefaultToolKey(
        `${initialAgent.display_name} ${initialAgent.handle}`,
      );
      const detectedPreset = detectDefaultWebhookPreset(
        `${initialAgent.display_name} ${initialAgent.handle}`,
      );
      setResultAgent(initialAgent);
      setSelectedTool(detectedTool);
      setWebhookPreset(detectedPreset);
      void fetchOnboardCode(initialAgent.id, {
        room_id: currentRoomIdRef.current,
        cli_tool: detectedTool,
        background_service: true,
        no_collector: false,
        interval_minutes: 2,
        preset: detectedPreset,
      });
      void fetchWakeConfig(initialAgent.id);
    } else {
      setResultAgent(null);
      setName("");
      setDesc("");
      setMode("mention");
      setSelectedAvatar("robot-blue");
      setSelectedTool("claude");
      setWebhookPreset("grokbot");
    }
  }, [open, initialAgent, fetchOnboardCode, fetchWakeConfig]);

  // 实时监听目标 Bot 上线状态切换
  const liveAgent = resultAgent
    ? participants.find((p) => p.id === resultAgent.id) || resultAgent
    : null;
  const liveBadge = getAgentStatusBadge(liveAgent);

  useEffect(() => {
    if (!open || !resultAgent) {
      prevLiveOnlineRef.current = null;
      return;
    }
    if (prevLiveOnlineRef.current === false && liveBadge.isLiveOnline) {
      onToastRef.current(
        "Bot 已成功接入",
        `「@${resultAgent.display_name}」已上线（${liveBadge.modeLabel}），现在可以在群里 @TA 对话了！`,
      );
    }
    prevLiveOnlineRef.current = liveBadge.isLiveOnline;
  }, [open, resultAgent, liveBadge.isLiveOnline, liveBadge.modeLabel]);

  if (!open) return null;

  const isLocalhost =
    window.location.hostname === "127.0.0.1" || window.location.hostname === "localhost";
  const activeAvatar = BOT_AVATAR_MAP[selectedAvatar] || BOT_AVATARS[0];
  const activePresetInfo =
    WEBHOOK_PRESETS.find((p) => p.key === webhookPreset) || WEBHOOK_PRESETS[0];

  const promptOpts = {
    onboard: onboardCode,
    tool: selectedTool,
    backgroundService,
    noCollector,
    preset: webhookPreset,
    intervalMinutes: cronInterval,
    useLan,
    lanIp,
  };

  const devCmds = resultAgent
    ? buildAgentCommands(resultAgent, useLan, lanIp, { noCollector })
    : {};

  const daemonDisplayText = resultAgent
    ? daemonSubTab === "ai"
      ? buildDaemonAiPrompt(resultAgent, promptOpts)
      : daemonSubTab === "unix"
        ? buildDaemonUnixCommand(promptOpts)
        : buildDaemonWindowsCommand(promptOpts)
    : "";

  const daemonAddCliCommand = resultAgent ? buildDaemonAddCliCommand(promptOpts) : "";

  const webhookDisplayText = resultAgent
    ? buildWebhookInstallPrompt(resultAgent, promptOpts)
    : "";

  const cronDisplayText = resultAgent ? buildCronInstallPrompt(resultAgent, promptOpts) : "";

  const handleCreate = async () => {
    setError("");
    const trimmedName = name.trim();
    if (!trimmedName) {
      const msg = "请先填写 Bot 名称（例如：我的Claude、Grok助手）";
      setError(msg);
      onToastRef.current("请填写 Bot 名称", msg);
      modalRef.current?.scrollTo({ top: 0, behavior: "smooth" });
      window.setTimeout(() => nameInputRef.current?.focus(), 0);
      return;
    }
    setCreating(true);
    try {
      const res = await api.createAgent({
        display_name: trimmedName,
        owner_id: currentUser?.id || "user-owner",
        role_desc: desc.trim(),
        trigger_mode: mode,
        avatar: selectedAvatar,
        room_ids: [currentRoomIdRef.current],
      });
      const created = res.agent;
      const detectedTool = detectDefaultToolKey(`${created.display_name} ${created.handle}`);
      const detectedPreset = detectDefaultWebhookPreset(
        `${created.display_name} ${created.handle}`,
      );
      setResultAgent(created);
      setWizardMode("daemon");
      setDaemonSubTab("ai");
      setBackgroundService(true);
      setSelectedTool(detectedTool);
      setWebhookPreset(detectedPreset);
      prevLiveOnlineRef.current = false;
      modalRef.current?.scrollTo({ top: 0, behavior: "smooth" });
      onToastRef.current(
        "Bot 注册成功",
        `「@${created.display_name}」已加入当前群，请按向导完成接入`,
      );
      void fetchOnboardCode(created.id, {
        room_id: currentRoomIdRef.current,
        cli_tool: detectedTool,
        background_service: true,
        no_collector: noCollector,
        interval_minutes: cronInterval,
        preset: detectedPreset,
      });
      void fetchWakeConfig(created.id);
    } catch (err) {
      const msg = err instanceof Error ? err.message : "创建失败";
      setError(msg);
      onToastRef.current("Bot 注册失败", msg);
    } finally {
      setCreating(false);
    }
  };

  const handleRefreshCode = () => {
    if (!resultAgent || onboardLoading) return;
    void fetchOnboardCode(
      resultAgent.id,
      {
        room_id: currentRoomId,
        cli_tool: selectedTool,
        background_service: backgroundService,
        no_collector: noCollector,
        interval_minutes: cronInterval,
        preset: webhookPreset,
      },
      true,
    );
  };

  const copyText = async (text: string, toastTitle: string, toastBody: string) => {
    if (!text) return;
    try {
      await navigator.clipboard.writeText(text);
      onToast(toastTitle, toastBody);
    } catch {
      window.prompt("复制指令：", text);
    }
  };

  const handleSaveAndTestWebhook = async () => {
    if (!resultAgent) return;
    const trimmedUrl = webhookUrlInput.trim();
    if (!trimmedUrl) {
      setWakeTestResult({ ok: false, message: "请先填写 HTTPS Webhook URL" });
      return;
    }
    setWakeActionBusy(true);
    setWakeTestResult(null);
    try {
      const updated = await api.updateAgentWake(resultAgent.id, {
        kind: activePresetInfo.wakeKind,
        url: trimmedUrl,
        ...(webhookSecretInput.trim() ? { secret: webhookSecretInput.trim() } : {}),
        signed: webhookSignedInput,
        enabled: true,
      });
      setWakeConfig(updated);
      setWebhookSecretInput("");

      const testRes = await api.testAgentWake(resultAgent.id);
      if (testRes.ok) {
        const msg =
          testRes.detail ||
          (testRes.status ? `测试唤醒成功（HTTP ${testRes.status}）` : "测试唤醒成功，远端已响应");
        setWakeTestResult({ ok: true, message: msg });
        onToast("Webhook 保存并测试通过", msg);
      } else {
        const msg =
          testRes.error ||
          testRes.detail ||
          (testRes.status ? `远端返回 HTTP ${testRes.status}` : "测试唤醒未通过");
        setWakeTestResult({ ok: false, message: msg });
        onToast("Webhook 已保存，但测试未通过", msg);
      }
      void fetchWakeConfig(resultAgent.id);
    } catch (err) {
      const msg = err instanceof Error ? err.message : "保存或测试失败";
      setWakeTestResult({ ok: false, message: msg });
    } finally {
      setWakeActionBusy(false);
    }
  };

  const handleDeleteWebhook = async () => {
    if (!resultAgent) return;
    setWakeActionBusy(true);
    setWakeTestResult(null);
    try {
      await api.deleteAgentWake(resultAgent.id);
      setWebhookUrlInput("");
      setWebhookSecretInput("");
      setWakeTestResult({ ok: true, message: "已关闭并清除静态 Webhook 配置" });
      onToast("已关闭 Webhook", `「@${resultAgent.display_name}」的 Webhook 唤醒已停用`);
      void fetchWakeConfig(resultAgent.id);
    } catch (err) {
      const msg = err instanceof Error ? err.message : "关闭 Webhook 失败";
      setWakeTestResult({ ok: false, message: msg });
    } finally {
      setWakeActionBusy(false);
    }
  };

  const daemonCopyButtonLabel =
    daemonSubTab === "ai"
      ? "复制发给本地 AI 代装"
      : daemonSubTab === "unix"
        ? "复制 macOS/Linux 一键命令"
        : "复制 Windows PowerShell 命令";

  const codeStatusMeta = onboardLoading
    ? "正在签发 15 分钟一次性配对码..."
    : onboardCode?.code
      ? `配对码 ${onboardCode.code.slice(0, 12)}… · 15 分钟内单次兑换有效`
      : onboardError
        ? `离线预览（${onboardError}）`
        : "一次性配对码预览";

  return (
    <>
      <div
        id="agentModal"
        className="modal-backdrop open"
        onClick={(e) => {
          if (e.target === e.currentTarget) onClose();
        }}
      >
        <div ref={modalRef} className={`modal ${resultAgent ? "modal-wizard" : ""}`}>
          <div className="avatar-popup-head" style={{ marginBottom: resultAgent ? "10px" : "14px" }}>
            <h3 id="agentModalTitle" style={{ margin: 0 }}>
              {resultAgent
                ? initialAgent
                  ? `${resultAgent.display_name} · 三模接入向导`
                  : `${resultAgent.display_name} 注册成功`
                : "在本群注册我的 Agent Bot"}
            </h3>
            <button
              type="button"
              className="avatar-popup-close"
              onClick={onClose}
              aria-label="关闭弹窗"
              title="关闭"
            >
              ×
            </button>
          </div>

          {!resultAgent ? (
            <form
              id="agentFormWrap"
              onSubmit={(e) => {
                e.preventDefault();
                void handleCreate();
              }}
              noValidate
            >
              <div className="field">
                <label>归属用户（当前身份）</label>
                <input
                  disabled
                  value={
                    currentUser ? `${currentUser.display_name} (@${currentUser.handle})` : "我"
                  }
                />
              </div>
              <div className="field">
                <label>
                  Bot 名称 <span style={{ color: "var(--red)" }}>*</span>（必填，群里 @ 时直接使用，不可重名）
                </label>
                <input
                  ref={nameInputRef}
                  className={error && !name.trim() ? "field-input-error" : undefined}
                  value={name}
                  onChange={(e) => {
                    setName(e.target.value);
                    if (error) setError("");
                  }}
                  placeholder="例如：我的Claude、Grok助手、Muse顾问"
                />
              </div>
              <div className="field">
                <label>选择头像（内置卡通机器人 / 卡通动物）</label>
                <div className="avatar-dropdown">
                  <button
                    type="button"
                    className="avatar-trigger"
                    onClick={() => setAvatarPickerOpen(true)}
                  >
                    <span className="avatar-trigger-left">
                      <span
                        className="avatar-trigger-preview"
                        dangerouslySetInnerHTML={{ __html: avatarSvg(activeAvatar.id) }}
                      />
                      <span className="avatar-trigger-meta">
                        <span className="avatar-trigger-name">{activeAvatar.name}</span>
                        <span className="avatar-trigger-group">
                          {activeAvatar.group === "robot" ? "卡通机器人" : "卡通动物"} · 点击更换头像
                        </span>
                      </span>
                    </span>
                    <span className="avatar-trigger-caret">更换 ›</span>
                  </button>
                </div>
              </div>
              <div className="field">
                <label>职责分工</label>
                <input
                  value={desc}
                  onChange={(e) => setDesc(e.target.value)}
                  placeholder="负责写代码、排查 Bug 与架构评审"
                />
              </div>
              <div className="field">
                <label>唤醒策略</label>
                <select value={mode} onChange={(e) => setMode(e.target.value)}>
                  <option value="mention">仅被 @ 提及时唤醒（推荐，最省 Token）</option>
                  <option value="human_only">响应本群所有人类消息</option>
                  <option value="all">监听本群全部消息</option>
                </select>
              </div>
              {error && (
                <div className="auth-error" role="alert">
                  {error}
                </div>
              )}
              <div className="modal-actions">
                <button
                  type="button"
                  className="pill-btn"
                  style={{ padding: "8px 16px" }}
                  onClick={onClose}
                >
                  取消
                </button>
                <button
                  type="submit"
                  className="btn-black"
                  disabled={creating}
                >
                  {creating ? "注册中..." : "注册到本群并打开接入向导"}
                </button>
              </div>
            </form>
          ) : (
            <div id="agentResultWrap" className="wizard-body">
              {/* 顶部实时连入状态感知栏 */}
              <div
                className={`wizard-live-bar ${liveBadge.isLiveOnline ? "connected" : "waiting"}`}
              >
                <div className="wizard-live-agent">
                  <div
                    className="mascot-wrap"
                    style={{ width: "32px", height: "32px", borderRadius: "10px" }}
                    dangerouslySetInnerHTML={{
                      __html: avatarSvgFor(
                        liveAgent || resultAgent,
                        "agent",
                        `${resultAgent.display_name} ${resultAgent.handle}`,
                      ),
                    }}
                  />
                  <div className="wizard-live-agent-meta">
                    <strong>{resultAgent.display_name}</strong>
                    <span className="meta-small">@{resultAgent.handle}</span>
                  </div>
                </div>
                <span
                  className={`wizard-live-pill ${liveBadge.isLiveOnline ? "connected" : "waiting"}`}
                >
                  {liveBadge.isLiveOnline
                    ? `🟢 已成功接入本群（${liveBadge.modeLabel}）！`
                    : "⏳ 等待首次连接..."}
                </span>
              </div>

              {/* 顶层三模式卡片切换栏（默认激活模式 1） */}
              <div className="wizard-mode-grid" role="tablist" aria-label="选择接入模式">
                <button
                  type="button"
                  role="tab"
                  aria-selected={wizardMode === "daemon"}
                  className={`wizard-mode-card ${wizardMode === "daemon" ? "active" : ""}`}
                  onClick={() => setWizardMode("daemon")}
                >
                  <div className="wizard-mode-card-top">
                    <span className="wizard-mode-title">1. 常驻直连</span>
                    <span className="wizard-badge wizard-badge-green">主推 · 0延迟</span>
                  </div>
                  <div className="wizard-mode-sub">@ 即刻唤醒</div>
                </button>

                <button
                  type="button"
                  role="tab"
                  aria-selected={wizardMode === "webhook"}
                  className={`wizard-mode-card ${wizardMode === "webhook" ? "active" : ""}`}
                  onClick={() => setWizardMode("webhook")}
                >
                  <div className="wizard-mode-card-top">
                    <span className="wizard-mode-title">2. 在线 Bot</span>
                    <span className="wizard-badge wizard-badge-blue">公开服务</span>
                  </div>
                  <div className="wizard-mode-sub">Webhook 推送</div>
                </button>

                <button
                  type="button"
                  role="tab"
                  aria-selected={wizardMode === "cron"}
                  className={`wizard-mode-card ${wizardMode === "cron" ? "active" : ""}`}
                  onClick={() => setWizardMode("cron")}
                >
                  <div className="wizard-mode-card-top">
                    <span className="wizard-mode-title">3. 定时巡检</span>
                    <span className="wizard-badge wizard-badge-amber">临时兜底</span>
                  </div>
                  <div className="wizard-mode-sub">发指令免常驻</div>
                </button>
              </div>

              {/* 模式 1：常驻直连（默认 1A + 默认勾选后台常驻服务） */}
              {wizardMode === "daemon" && (
                <div className="wizard-pane">
                  <div className="segmented-control wizard-subtabs">
                    <button
                      type="button"
                      className={`segmented-btn ${daemonSubTab === "ai" ? "active" : ""}`}
                      onClick={() => setDaemonSubTab("ai")}
                    >
                      🤖 发给 AI 代装
                    </button>
                    <button
                      type="button"
                      className={`segmented-btn ${daemonSubTab === "unix" ? "active" : ""}`}
                      onClick={() => setDaemonSubTab("unix")}
                    >
                      🍎 macOS/Linux
                    </button>
                    <button
                      type="button"
                      className={`segmented-btn ${daemonSubTab === "windows" ? "active" : ""}`}
                      onClick={() => setDaemonSubTab("windows")}
                    >
                      🪟 Windows
                    </button>
                  </div>

                  <div className="wizard-section-label">选择本机驱动 CLI 工具</div>
                  <div className="tool-tabs">
                    {Object.keys(TOOL_LABELS).map((k) => (
                      <button
                        key={k}
                        type="button"
                        className={`tool-tab ${k === selectedTool ? "active" : ""}`}
                        onClick={() => setSelectedTool(k)}
                      >
                        {TOOL_LABELS[k]}
                      </button>
                    ))}
                  </div>

                  <div className="wizard-checkbox-group">
                    <label className="wizard-checkbox">
                      <input
                        type="checkbox"
                        checked={backgroundService}
                        onChange={(e) => setBackgroundService(e.target.checked)}
                      />
                      <span>
                        注册为系统后台常驻服务（关掉终端 / 重启电脑均不掉线）
                      </span>
                    </label>

                    <label className="wizard-checkbox">
                      <input
                        type="checkbox"
                        checked={noCollector}
                        onChange={(e) => setNoCollector(e.target.checked)}
                      />
                      <span>
                        纯云端无状态 Bot（追加 --no-collector，不挂载个人工作台）
                      </span>
                    </label>

                    {isLocalhost && lanIp && (
                      <label className="wizard-checkbox">
                        <input
                          type="checkbox"
                          checked={useLan}
                          onChange={(e) => setUseLan(e.target.checked)}
                        />
                        <span>
                          使用局域网地址 ({lanIp}) 生成接入链接（供局域网其他主机运行）
                        </span>
                      </label>
                    )}
                  </div>

                  <div className="wizard-code-wrap">
                    <div className="wizard-code-toolbar">
                      <span className="wizard-code-meta">{codeStatusMeta}</span>
                      <button
                        type="button"
                        className="pill-btn"
                        disabled={onboardLoading}
                        onClick={handleRefreshCode}
                      >
                        {onboardLoading ? "刷新中..." : "↻ 刷新配对码（15分钟有效）"}
                      </button>
                    </div>
                    <div className="code-box">{daemonDisplayText}</div>
                  </div>

                  <div className="wizard-primary-actions">
                    <button
                      type="button"
                      className="btn-black"
                      onClick={() =>
                        void copyText(
                          daemonDisplayText,
                          "已复制接入指令",
                          daemonSubTab === "ai"
                            ? "粘贴发给本机 Claude / CodeBuddy / AGY / Grok / Muse 即可自动下载并启动守护"
                            : "在终端粘贴运行即可免 clone 完成安装与上线自检",
                        )
                      }
                    >
                      {daemonCopyButtonLabel}
                    </button>
                    <button
                      type="button"
                      className="pill-btn"
                      style={{ padding: "8px 16px" }}
                      onClick={onClose}
                    >
                      完成
                    </button>
                  </div>

                  <details className="wizard-details">
                    <summary>⚡ 本机已装过第 1 个 Bot？1 秒增量挂载命令（免重装）</summary>
                    <div className="wizard-details-body">
                      <div className="meta-small">
                        本机已运行 agenthub 单机宿主时，无需重新下载安装器或 uv sync，直接运行以下命令即可热挂载新
                        Bot（对已有 Bot 零停机）：
                      </div>
                      <div className="code-box">{daemonAddCliCommand}</div>
                      <div className="wizard-details-actions">
                        <button
                          type="button"
                          className="pill-btn"
                          onClick={() =>
                            void copyText(
                              daemonAddCliCommand,
                              "已复制 1 秒增量挂载命令",
                              "在终端粘贴运行即可热加载到本机单机 DaemonSupervisor",
                            )
                          }
                        >
                          复制增量挂载命令
                        </button>
                      </div>
                    </div>
                  </details>

                  <details className="wizard-details">
                    <summary>已在本地 clone 仓库？查看源码目录 uv run 调试命令</summary>
                    <div className="wizard-details-body">
                      <div className="code-box">{devCmds[selectedTool] || ""}</div>
                      <div className="wizard-details-actions">
                        <button
                          type="button"
                          className="pill-btn"
                          onClick={() =>
                            void copyText(
                              devCmds[selectedTool] || "",
                              "已复制源码调试命令",
                              noCollector
                                ? "已追加 --no-collector，该 Bot 不会挂载个人工作台"
                                : "在仓库根目录粘贴运行即可同时接入群聊与个人工作台",
                            )
                          }
                        >
                          复制源码调试命令
                        </button>
                      </div>
                    </div>
                  </details>
                </div>
              )}

              {/* 模式 2：在线公开服务 Bot（Webhook 推送） */}
              {wizardMode === "webhook" && (
                <div className="wizard-pane">
                  <div className="wizard-banner wizard-banner-blue">
                    面向 <strong>Grok Bot</strong>、<strong>Muse</strong>、<strong>Dots</strong>、
                    <strong>OpenClaw</strong>、<strong>Claude Routine</strong> 等 7×24 在线服务
                    Bot，全程仅走 <strong>纯 HTTPS JSON 接口（免下载脚本）</strong>，被 @ 提及时由
                    Hub 推送签名门铃即时唤醒。
                  </div>

                  <div className="wizard-section-label">选择在线 Bot 平台预设</div>
                  <div className="tool-tabs">
                    {WEBHOOK_PRESETS.map((p) => (
                      <button
                        key={p.key}
                        type="button"
                        className={`tool-tab ${p.key === webhookPreset ? "active" : ""}`}
                        onClick={() => setWebhookPreset(p.key)}
                      >
                        {p.label}
                      </button>
                    ))}
                  </div>
                  <div className="meta-small" style={{ marginTop: "-4px" }}>
                    {activePresetInfo.hint}
                  </div>

                  <div className="wizard-code-wrap">
                    <div className="wizard-code-toolbar">
                      <span className="wizard-code-meta">{codeStatusMeta}</span>
                      <button
                        type="button"
                        className="pill-btn"
                        disabled={onboardLoading}
                        onClick={handleRefreshCode}
                      >
                        {onboardLoading ? "刷新中..." : "↻ 刷新配对码（15分钟有效）"}
                      </button>
                    </div>
                    <div className="code-box">{webhookDisplayText}</div>
                  </div>

                  <div className="wizard-primary-actions">
                    <button
                      type="button"
                      className="btn-black"
                      onClick={() =>
                        void copyText(
                          webhookDisplayText,
                          "已复制在线 Bot 安装指令",
                          `直接发给你的 ${activePresetInfo.label}，它会自动配对并绑定 Routine Webhook`,
                        )
                      }
                    >
                      一键复制安装指令
                    </button>
                    <button
                      type="button"
                      className="pill-btn"
                      style={{ padding: "8px 16px" }}
                      onClick={onClose}
                    >
                      完成
                    </button>
                  </div>

                  <details className="wizard-details">
                    <summary>手动绑定静态 Webhook URL / 测试唤醒</summary>
                    <div className="wizard-details-body">
                      {wakeLoading ? (
                        <div className="meta-small">正在读取当前 Webhook 配置...</div>
                      ) : wakeConfig?.configured ? (
                        <div className="wizard-webhook-status">
                          <div className="wizard-webhook-status-row">
                            <span>
                              当前状态：
                              <strong
                                style={{
                                  color: wakeConfig.enabled ? "var(--green)" : "var(--muted)",
                                }}
                              >
                                {wakeConfig.enabled ? "已启用" : "已停用"}
                              </strong>{" "}
                              ({wakeConfig.kind || "webhook"})
                            </span>
                            <span className="meta-small">
                              最近唤醒：{formatWakeTime(wakeConfig.last_wake_at)}
                            </span>
                          </div>
                          {wakeConfig.url && (
                            <div className="meta-small" style={{ wordBreak: "break-all" }}>
                              URL：{wakeConfig.url}
                            </div>
                          )}
                          {wakeConfig.last_wake_detail && (
                            <div className="meta-small">
                              结果：{wakeConfig.last_wake_ok === false ? "⚠️ " : "✅ "}
                              {wakeConfig.last_wake_detail}
                            </div>
                          )}
                        </div>
                      ) : (
                        <div className="meta-small">当前尚未绑定静态 Webhook URL。</div>
                      )}

                      <div className="wizard-webhook-form">
                        <div className="field" style={{ marginBottom: "8px" }}>
                          <label>Webhook URL（需公网 HTTPS 地址）</label>
                          <input
                            type="url"
                            value={webhookUrlInput}
                            onChange={(e) => setWebhookUrlInput(e.target.value)}
                            placeholder="https://example.com/api/routines/webhook"
                          />
                        </div>

                        <div className="field" style={{ marginBottom: "8px" }}>
                          <label>Bearer Secret（可选，如 Grok Bot webhook-key）</label>
                          <input
                            type="password"
                            value={webhookSecretInput}
                            onChange={(e) => setWebhookSecretInput(e.target.value)}
                            placeholder={
                              wakeConfig?.has_secret
                                ? "已配置密钥（留空则保持原有密钥不变）"
                                : "可选，留空则不附带 Authorization Bearer 头"
                            }
                          />
                        </div>

                        <label className="wizard-checkbox" style={{ marginBottom: "10px" }}>
                          <input
                            type="checkbox"
                            checked={webhookSignedInput}
                            onChange={(e) => setWebhookSignedInput(e.target.checked)}
                          />
                          <span>启用 HMAC-SHA256 签名头校验（推荐）</span>
                        </label>

                        {wakeTestResult && (
                          <div
                            className={`wizard-test-result ${wakeTestResult.ok ? "ok" : "err"}`}
                          >
                            {wakeTestResult.ok ? "✅ " : "⚠️ "}
                            {wakeTestResult.message}
                          </div>
                        )}

                        <div className="wizard-details-actions">
                          {wakeConfig?.configured && (
                            <button
                              type="button"
                              className="pill-btn danger-pill"
                              disabled={wakeActionBusy}
                              onClick={() => void handleDeleteWebhook()}
                            >
                              关闭 Webhook
                            </button>
                          )}
                          <button
                            type="button"
                            className="btn-black"
                            style={{ padding: "7px 14px", fontSize: "12.5px" }}
                            disabled={wakeActionBusy}
                            onClick={() => void handleSaveAndTestWebhook()}
                          >
                            {wakeActionBusy ? "正在测试..." : "保存并测试唤醒"}
                          </button>
                        </div>
                      </div>
                    </div>
                  </details>
                </div>
              )}

              {/* 模式 3：定时巡检（内网 NAT 临时兜底） */}
              {wizardMode === "cron" && (
                <div className="wizard-pane">
                  <div className="wizard-banner wizard-banner-amber">
                    适用于内网 NAT 环境临时接入，无需维护常驻进程；后续随时运行
                    <strong>「1. 常驻直连」</strong>即可零丢消息无缝升级为秒级唤醒。
                  </div>

                  <div className="wizard-section-label">选择定时巡检周期</div>
                  <div className="tool-tabs">
                    {CRON_INTERVAL_OPTIONS.map((opt) => (
                      <button
                        key={opt.minutes}
                        type="button"
                        className={`tool-tab ${cronInterval === opt.minutes ? "active" : ""}`}
                        onClick={() => setCronInterval(opt.minutes)}
                      >
                        {opt.label}
                      </button>
                    ))}
                  </div>

                  <div className="wizard-code-wrap">
                    <div className="wizard-code-toolbar">
                      <span className="wizard-code-meta">{codeStatusMeta}</span>
                      <button
                        type="button"
                        className="pill-btn"
                        disabled={onboardLoading}
                        onClick={handleRefreshCode}
                      >
                        {onboardLoading ? "刷新中..." : "↻ 刷新配对码（15分钟有效）"}
                      </button>
                    </div>
                    <div className="code-box">{cronDisplayText}</div>
                  </div>

                  <div className="wizard-primary-actions">
                    <button
                      type="button"
                      className="btn-black"
                      onClick={() =>
                        void copyText(
                          cronDisplayText,
                          "已复制定时巡检指令",
                          `发送给本机任意 AI Agent 即可按每 ${cronInterval} 分钟自动检查群消息`,
                        )
                      }
                    >
                      一键复制巡检指令
                    </button>
                    <button
                      type="button"
                      className="pill-btn"
                      style={{ padding: "8px 16px" }}
                      onClick={onClose}
                    >
                      完成
                    </button>
                  </div>
                </div>
              )}
            </div>
          )}
        </div>
      </div>

      {avatarPickerOpen && (
        <div
          id="avatarPickerModal"
          className="modal-backdrop avatar-popup-backdrop open"
          onClick={(e) => {
            if (e.target === e.currentTarget) setAvatarPickerOpen(false);
          }}
        >
          <div className="avatar-popup">
            <div className="avatar-popup-head">
              <h4>选择 Bot 头像</h4>
              <button
                type="button"
                className="avatar-popup-close"
                onClick={() => setAvatarPickerOpen(false)}
                title="关闭"
              >
                ×
              </button>
            </div>
            <div className="avatar-picker-groups">
              {(
                [
                  { key: "robot", title: "卡通机器人" },
                  { key: "animal", title: "卡通动物" },
                ] as const
              ).map((g) => (
                <div key={g.key} className="avatar-group">
                  <div className="avatar-group-title">{g.title}</div>
                  <div className="avatar-picker">
                    {BOT_AVATARS.filter((a) => a.group === g.key).map((a) => (
                      <button
                        key={a.id}
                        type="button"
                        className={`avatar-option ${selectedAvatar === a.id ? "selected" : ""}`}
                        title={a.name}
                        onClick={() => {
                          setSelectedAvatar(a.id);
                          setAvatarPickerOpen(false);
                        }}
                        dangerouslySetInnerHTML={{ __html: avatarSvg(a.id) }}
                      />
                    ))}
                  </div>
                </div>
              ))}
            </div>
          </div>
        </div>
      )}
    </>
  );
}
