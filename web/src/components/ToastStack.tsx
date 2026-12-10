import type { ToastItem } from "../types";

interface ToastStackProps {
  toasts: ToastItem[];
  onDismiss: (id: string) => void;
  onSelectRoom: (roomId: string) => void;
}

export function ToastStack({ toasts, onDismiss, onSelectRoom }: ToastStackProps) {
  return (
    <div id="toastStack" className="toast-stack">
      {toasts.map((t) => (
        <div
          key={t.id}
          className="toast"
          onClick={() => {
            if (t.roomId) onSelectRoom(t.roomId);
            onDismiss(t.id);
          }}
        >
          <div className="toast-title">{t.title}</div>
          <div className="toast-body">{t.body}</div>
        </div>
      ))}
    </div>
  );
}
