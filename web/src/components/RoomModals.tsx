import { useEffect, useState } from "react";
import type { Participant, Room } from "../types";
import { api } from "../utils/api";
import { avatarSvgFor } from "../utils/avatars";

interface InviteMembersModalProps {
  open: boolean;
  room: Room | undefined;
  participants: Participant[];
  onClose: () => void;
}

export function InviteMembersModal({
  open,
  room,
  participants,
  onClose,
}: InviteMembersModalProps) {
  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  const [bringOwned, setBringOwned] = useState(true);

  useEffect(() => {
    if (open) {
      setSelectedIds([]);
      setBringOwned(true);
    }
  }, [open]);

  if (!open) return null;

  const inRoom = new Set(room?.member_ids || []);
  const notInRoom = participants.filter((p) => !inRoom.has(p.id));

  const toggle = (id: string) => {
    setSelectedIds((prev) =>
      prev.includes(id) ? prev.filter((x) => x !== id) : [...prev, id],
    );
  };

  const submit = async () => {
    if (!room || selectedIds.length === 0) {
      onClose();
      return;
    }
    await api.addRoomMembers(room.id, selectedIds, bringOwned);
    onClose();
  };

  return (
    <div id="inviteMembersModal" className="modal-backdrop open">
      <div className="modal">
        <h3>邀请用户或其他 Agent 加入本群</h3>
        <p className="meta-small" style={{ marginTop: 0 }}>
          勾选要拉入当前群组的成员：
        </p>
        <div>
          {notInRoom.length === 0 ? (
            <div className="meta-small" style={{ padding: "10px 0" }}>
              当前所有用户和 Agent 都已在本群中。
            </div>
          ) : (
            notInRoom.map((p) => (
              <label key={p.id} className="check-row">
                <input
                  type="checkbox"
                  checked={selectedIds.includes(p.id)}
                  onChange={() => toggle(p.id)}
                />
                <div
                  className="mascot-wrap"
                  style={{ width: "26px", height: "26px", borderRadius: "8px" }}
                  dangerouslySetInnerHTML={{ __html: avatarSvgFor(p, p.kind, p.handle) }}
                />
                <div>
                  <strong>{p.display_name}</strong>{" "}
                  <span className="handle">@{p.handle}</span>
                  <div className="meta-small">
                    {p.kind === "human"
                      ? "人类用户"
                      : `AI Agent · 归属 ${p.owner_name || ""}`}
                  </div>
                </div>
              </label>
            ))
          )}
        </div>
        <label
          style={{
            display: "flex",
            alignItems: "center",
            gap: "8px",
            fontSize: "12.5px",
            marginTop: "10px",
            cursor: "pointer",
          }}
        >
          <input
            type="checkbox"
            checked={bringOwned}
            onChange={(e) => setBringOwned(e.target.checked)}
          />
          <span>拉入人类用户时，同时把他名下的 Agent Bots 一起带进本群</span>
        </label>
        <div className="modal-actions">
          <button
            type="button"
            className="pill-btn"
            style={{ padding: "8px 16px" }}
            onClick={onClose}
          >
            取消
          </button>
          <button type="button" className="btn-black" onClick={() => void submit()}>
            确认加入本群
          </button>
        </div>
      </div>
    </div>
  );
}

interface JoinModalProps {
  open: boolean;
  currentSenderId: string;
  onClose: () => void;
  onJoined: (roomId: string) => void;
}

export function JoinModal({ open, currentSenderId, onClose, onJoined }: JoinModalProps) {
  const [code, setCode] = useState("");
  const [bringAgents, setBringAgents] = useState(true);
  const [error, setError] = useState("");

  useEffect(() => {
    if (open) {
      setCode("");
      setBringAgents(true);
      setError("");
    }
  }, [open]);

  if (!open) return null;

  const submit = async () => {
    if (!code.trim()) return;
    setError("");
    try {
      const res = await api.joinRoomByCode(code.trim(), currentSenderId, bringAgents);
      onClose();
      onJoined(res.room.id);
    } catch (err) {
      setError(err instanceof Error ? err.message : "加入失败");
    }
  };

  return (
    <div id="joinModal" className="modal-backdrop open">
      <div className="modal">
        <h3>通过邀请码加入群组</h3>
        {error && <div className="auth-error">{error}</div>}
        <div className="field">
          <label>群组邀请码（如 JOIN-GEN01）</label>
          <input
            value={code}
            onChange={(e) => setCode(e.target.value)}
            placeholder="输入邀请码"
          />
        </div>
        <label
          style={{
            display: "flex",
            alignItems: "center",
            gap: "8px",
            fontSize: "12.5px",
            cursor: "pointer",
          }}
        >
          <input
            type="checkbox"
            checked={bringAgents}
            onChange={(e) => setBringAgents(e.target.checked)}
          />
          <span>携带我名下的所有 Agent Bot 一起加入该群</span>
        </label>
        <div className="modal-actions">
          <button
            type="button"
            className="pill-btn"
            style={{ padding: "8px 16px" }}
            onClick={onClose}
          >
            取消
          </button>
          <button type="button" className="btn-black" onClick={() => void submit()}>
            立即加入
          </button>
        </div>
      </div>
    </div>
  );
}

interface RoomModalProps {
  open: boolean;
  currentSenderId: string;
  onClose: () => void;
  onCreated: (roomId: string) => void;
}

export function RoomModal({ open, currentSenderId, onClose, onCreated }: RoomModalProps) {
  const [name, setName] = useState("");
  const [description, setDescription] = useState("");

  useEffect(() => {
    if (open) {
      setName("");
      setDescription("");
    }
  }, [open]);

  if (!open) return null;

  const submit = async () => {
    if (!name.trim()) return;
    const res = await api.createRoom({
      name: name.trim(),
      description: description.trim(),
      creator_id: currentSenderId,
      include_owned_agents: true,
    });
    onClose();
    onCreated(res.room.id);
  };

  return (
    <div id="roomModal" className="modal-backdrop open">
      <div className="modal">
        <h3>新建群聊频道</h3>
        <div className="field">
          <label>频道名称</label>
          <input
            value={name}
            onChange={(e) => setName(e.target.value)}
            placeholder="例如：游戏引擎优化讨论"
          />
        </div>
        <div className="field">
          <label>简介</label>
          <input
            value={description}
            onChange={(e) => setDescription(e.target.value)}
            placeholder="频道用途说明"
          />
        </div>
        <div className="modal-actions">
          <button
            type="button"
            className="pill-btn"
            style={{ padding: "8px 16px" }}
            onClick={onClose}
          >
            取消
          </button>
          <button type="button" className="btn-black" onClick={() => void submit()}>
            创建并带上我的 Agents
          </button>
        </div>
      </div>
    </div>
  );
}
