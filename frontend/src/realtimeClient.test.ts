import { afterEach, describe, expect, it, vi } from "vitest";
import { RealtimeClient } from "./realtimeClient";

function setup() {
  vi.stubGlobal("WebSocket", { OPEN: 1 });
  const events = vi.fn();
  const client = new RealtimeClient(events);
  const state = client as any;
  const nodes: any[] = [];
  state.socket = { readyState: 1, send: vi.fn(), close: vi.fn() };
  state.context = {
    currentTime: 0,
    state: "running",
    destination: {},
    createBuffer: (_channels: number, samples: number, rate: number) => ({
      duration: samples / rate,
      getChannelData: () => new Float32Array(samples),
    }),
    createBufferSource: () => {
      const node = {
        connect: vi.fn(),
        disconnect: vi.fn(),
        start: vi.fn(),
        stop: vi.fn(),
        onended: null as null | (() => void),
      };
      nodes.push(node);
      return node;
    },
    close: vi.fn(async () => {}),
  };
  state.generation = 7;
  return { client, state, nodes, events };
}

function packet(generation: number, sequence: number) {
  const result = new ArrayBuffer(28);
  const view = new DataView(result);
  view.setUint32(0, generation);
  view.setUint32(4, sequence);
  return result;
}

afterEach(() => {
  vi.unstubAllGlobals();
  vi.useRealTimers();
});

describe("real-time playback", () => {
  it("discards obsolete audio and acknowledges only completed playout", async () => {
    vi.useFakeTimers();
    const { client, state, nodes } = setup();
    state.play(packet(6, 1));
    expect(nodes).toHaveLength(0);
    state.play(packet(7, 1));
    expect(nodes).toHaveLength(1);
    expect(state.socket.send).not.toHaveBeenCalled();
    nodes[0].onended();
    expect(JSON.parse(state.socket.send.mock.calls[0][0])).toEqual({
      type: "played",
      generation: 7,
      sequence: 1,
    });
    await client.stop();
  });

  it("stops queued audio immediately on interruption without false acknowledgements", async () => {
    vi.useFakeTimers();
    const { client, state, nodes } = setup();
    state.listening = true;
    state.play(packet(7, 1));
    client.interrupt();
    expect(nodes[0].stop).toHaveBeenCalledOnce();
    expect(nodes[0].onended).toBeNull();
    expect(state.discard).toBe(true);
    state.play(packet(7, 2));
    expect(nodes).toHaveLength(1);
    expect(JSON.parse(state.socket.send.mock.calls[0][0])).toEqual({
      type: "interrupt",
    });
    await client.stop();
  });

  it("orders acknowledgements when browser ended callbacks arrive out of order", async () => {
    vi.useFakeTimers();
    const { client, state, nodes } = setup();
    state.play(packet(7, 1));
    state.play(packet(7, 2));
    nodes[1].onended();
    expect(state.socket.send).not.toHaveBeenCalled();
    nodes[0].onended();
    expect(
      state.socket.send.mock.calls.map(
        (call: string[]) => JSON.parse(call[0]).sequence,
      ),
    ).toEqual([1, 2]);
    await client.stop();
  });
});
