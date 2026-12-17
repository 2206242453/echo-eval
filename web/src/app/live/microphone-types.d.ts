interface EchoLiveMicrophone {
  open(): Promise<void>;
  start(): void;
  stop(): Promise<void>;
  cancel(): void;
}

type TalkCommand = { type: "mic-start" | "mic-stop" | "mic-cancel"; utteranceId: string };
type TalkPhase = "idle" | "permission" | "connecting" | "live" | "stopping";

interface EchoLiveTalk {
  start(): Promise<void>;
  stop(): Promise<void>;
  cancel(message?: string): void;
  status(event: { phase: string; utteranceId?: string; message: string }): void;
  dispose(): void;
}

interface Window {
  EchoLiveTalk: new (callbacks: {
    send: (value: TalkCommand | ArrayBuffer) => boolean;
    onState: (phase: TalkPhase, seconds: number, level: number) => void;
    onError: (message: string) => void;
  }) => EchoLiveTalk;
  EchoLiveMicrophone: new (callbacks: {
    onPacket: (pcm: ArrayBuffer) => void;
    onLevel?: (level: number) => void;
    onError?: (message: string) => void;
  }) => EchoLiveMicrophone;
}
