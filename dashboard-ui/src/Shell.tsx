import React, { useEffect, useRef, useState } from "react";

declare global {
  interface Window { openFereldShell(token: string): WebSocket }
}

// Colour and cursor codes mean nothing in a <pre>.
const ANSI = /\x1b\[[0-9;?]*[ -/]*[@-~]/g;

export function Shell({ token }: { token: string }) {
  const [socket, setSocket] = useState<WebSocket | null>(null);
  const [connected, setConnected] = useState(false);
  const [output, setOutput] = useState("");
  const [command, setCommand] = useState("");
  const screen = useRef<HTMLPreElement>(null);

  useEffect(() => () => { socket?.close(); }, [socket]);
  useEffect(() => { screen.current?.scrollTo(0, screen.current.scrollHeight); }, [output]);

  function connect() {
    try {
      const ws = window.openFereldShell(token);
      setSocket(ws);
      setOutput("");
      ws.onopen = () => setConnected(true);
      ws.onmessage = event => setOutput(previous => (previous + event.data).slice(-65536));
      ws.onclose = event => {
        setConnected(false);
        setSocket(null);
        setOutput(previous => previous + "\nSession closed (" + event.code + ")");
      };
    } catch {
      setOutput("Could not open a session with this API key.");
    }
  }

  return <section className="block">
    <p>Opens a shell in a new container on the first free worker.</p>
    <div className="row">
      <button onClick={() => socket ? socket.close() : connect()}>{socket ? "Disconnect" : "Open shell"}</button>
    </div>
    <pre ref={screen} className="terminal" aria-live="polite">{output.replace(ANSI, "").replace(/\r/g, "")}</pre>
    <form className="row" onSubmit={event => {
      event.preventDefault();
      if (socket?.readyState === WebSocket.OPEN) {
        socket.send(command + "\n");
        setCommand("");
      }
    }}>
      <input className="mono" aria-label="Shell command" disabled={!connected} value={command} onChange={e => setCommand(e.target.value)} />
      <button disabled={!connected || !command}>Run</button>
    </form>
  </section>;
}
