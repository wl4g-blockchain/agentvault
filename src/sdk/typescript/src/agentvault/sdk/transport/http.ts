import {
  trace,
  SpanKind,
  SpanStatusCode,
  isSpanContextValid,
  type Span,
} from "@opentelemetry/api";
import type { HttpConfig } from "../config/config.js";
import {
  ApiError,
  readBounded,
  type OwnedVaultTransport,
} from "./transport.js";
import { randomBytes } from "node:crypto";
export class HttpVaultTransport implements OwnedVaultTransport {
  private closed = false;
  private readonly pending = new Set<AbortController>();
  constructor(private readonly config: HttpConfig) {}
  async request<T>(
    method: "GET" | "POST",
    path: string,
    body?: unknown,
  ): Promise<T> {
    const parent = trace.getActiveSpan()?.spanContext();
    return trace
      .getTracer("agentvault.sdk")
      .startActiveSpan(
        "agentvault.sdk.transport.http",
        { kind: SpanKind.CLIENT },
        async (span) => {
          try {
            const value = await this.sendRequest<T>(
              method,
              path,
              body,
              span,
              parent?.spanId,
            );
            span.setStatus({ code: SpanStatusCode.OK });
            return value;
          } catch (error) {
            span.setAttribute(
              "error.type",
              error instanceof Error ? error.name : "Error",
            );
            span.setStatus({
              code: SpanStatusCode.ERROR,
              message: "Vault HTTP request failed",
            });
            throw error;
          } finally {
            span.end();
          }
        },
      );
  }
  private async sendRequest<T>(
    method: "GET" | "POST",
    path: string,
    body: unknown,
    span: Span,
    parentSpanId?: string,
  ): Promise<T> {
    if (this.closed) throw new Error("AgentVault HTTP transport is closed");
    if (!path.startsWith("/api/v1/") || path.includes("\\"))
      throw new Error("invalid AgentVault HTTP request");
    const payload = body === undefined ? undefined : JSON.stringify(body);
    if (
      payload !== undefined &&
      Buffer.byteLength(payload) > this.config.maxResponseBytes
    )
      throw new Error("AgentVault HTTP request exceeds configured limit");
    const controller = new AbortController();
    this.pending.add(controller);
    const timer = setTimeout(() => controller.abort(), this.config.timeoutMs);
    const context = span.spanContext(),
      valid =
        isSpanContextValid(context) &&
        (context.spanId !== parentSpanId || span.isRecording());
    const traceId = isSpanContextValid(context)
      ? context.traceId
      : randomBytes(16).toString("hex");
    const spanId = valid ? context.spanId : randomBytes(8).toString("hex");
    const flags = valid
      ? context.traceFlags.toString(16).padStart(2, "0")
      : "01";
    console.info(
      JSON.stringify({
        event_name: "agentvault.sdk.transport.http.produced",
        trace_id: traceId,
        span_id: spanId,
        parent_id: parentSpanId && parentSpanId !== spanId ? parentSpanId : "",
      }),
    );
    const headers: Record<string, string> = {
      accept: "application/json",
      traceparent: `00-${traceId}-${spanId}-${flags}`,
    };
    if (payload !== undefined) headers["content-type"] = "application/json";
    if (this.config.authguardBearer)
      headers["authorization"] = `Bearer ${this.config.authguardBearer}`;
    try {
      const response = await fetch(
        this.config.baseUrl.replace(/\/$/, "") + path,
        {
          method,
          headers,
          ...(payload === undefined ? {} : { body: payload }),
          redirect: "manual",
          signal: controller.signal,
        },
      );
      const raw = await readBounded(response, this.config.maxResponseBytes);
      let value: unknown;
      try {
        value = JSON.parse(new TextDecoder().decode(raw));
      } catch {
        if (response.ok) throw new Error("invalid AgentVault HTTP response");
      }
      if (!response.ok) {
        const detail = (
          value as { error?: { code?: string; message?: string } } | undefined
        )?.error;
        throw new ApiError(
          response.status,
          detail?.code ?? "TRANSPORT_ERROR",
          detail?.message ?? "AgentVault HTTP request failed",
        );
      }
      return value as T;
    } finally {
      clearTimeout(timer);
      this.pending.delete(controller);
    }
  }
  close(): void {
    this.closed = true;
    for (const request of this.pending) request.abort();
    this.pending.clear();
  }
}
