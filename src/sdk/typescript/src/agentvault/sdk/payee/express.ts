import { JSONRPCMessageSchema } from "@modelcontextprotocol/sdk/types.js";
import {
  context,
  trace,
  isSpanContextValid,
  defaultTextMapGetter,
} from "@opentelemetry/api";
import { W3CTraceContextPropagator } from "@opentelemetry/core";
import type { TaskStore, ServerCallContext } from "@a2a-js/sdk/server";
import { A2APaymentCall } from "./a2a.js";
import { A2ACall } from "../model/a2a.js";
import type { PayeeOperation } from "../model/payee.js";
import { createHash } from "node:crypto";
import express, { type RequestHandler } from "express";
import type { PaymentChallenge } from "../model/base.js";
import type { PaymentProtocol } from "../protocol/adapter.js";
import { ApiError } from "../transport/transport.js";
import { InvalidPaymentError, type PayeeMiddleware } from "./payee.js";

export interface ExpressPayeeRoute {
  method: string;
  path: string;
  scenarioId: string;
  priceId: string;
  resource: string;
  origin: string;
  protocol?: string;
  mcpTool?: string;
  a2aTaskStore?: TaskStore;
}

interface McpCall {
  readonly id: string | number;
  readonly meta: Record<string, unknown>;
  readonly canonicalBody: Buffer;
}

export function mcpToolRoute(
  path: string,
  tool: string,
  scenarioId: string,
  priceId: string,
  resource: string,
  origin: string,
): ExpressPayeeRoute {
  return mcpToolRouteWithProtocol(
    path,
    tool,
    scenarioId,
    priceId,
    resource,
    origin,
    "x402",
  );
}

export function mcpToolRouteWithProtocol(
  path: string,
  tool: string,
  scenarioId: string,
  priceId: string,
  resource: string,
  origin: string,
  protocol: string,
): ExpressPayeeRoute {
  return {
    method: "POST",
    path,
    scenarioId,
    priceId,
    resource,
    origin,
    protocol,
    mcpTool: tool,
  };
}

/** Express middleware that protects only explicitly registered routes. */
export class ExpressPayeeMiddleware {
  constructor(
    private readonly core: PayeeMiddleware,
    private readonly routes: readonly ExpressPayeeRoute[],
    private readonly maxBodyBytes = 1024 * 1024,
  ) {
    if (maxBodyBytes <= 0) throw new Error("maxBodyBytes must be positive");
    if (routes.some((route) => route.mcpTool && route.a2aTaskStore))
      throw new Error("MCP and A2A routes are mutually exclusive");
  }

  handlers(): RequestHandler[] {
    return [
      express.raw({ type: "*/*", limit: this.maxBodyBytes }),
      this.handler(),
    ];
  }

  handler(): RequestHandler {
    const handle: RequestHandler = async (request, response, next) => {
      const route = this.routes.find(
        (value) =>
          value.method.toUpperCase() === request.method &&
          value.path === request.path,
      );
      if (!route) {
        next();
        return;
      }
      let captured:
        | ReturnType<ExpressPayeeMiddleware["captureResponse"]>
        | undefined;
      let body: Buffer = Buffer.alloc(0);
      try {
        if (!Buffer.isBuffer(request.body))
          throw new InvalidCredentialError(
            "Express raw body middleware was not installed",
          );
        let call: McpCall | A2APaymentCall | undefined = route.mcpTool
          ? this.mcpCall(request.body, route.mcpTool)
          : undefined;
        if (route.mcpTool && !call) {
          next();
          return;
        }
        if (
          route.a2aTaskStore &&
          !A2ACall.parse(request.body, this.maxBodyBytes)
        ) {
          next();
          return;
        }
        const headers = this.headers(request),
          runId = this.textHeader(request.headers["x-run-id"]);
        if (!runId) {
          response
            .status(400)
            .json({
              error: {
                code: "PAYMENT_CONTEXT_REQUIRED",
                message: "x-run-id is required",
              },
            });
          return;
        }
        const operation: PayeeOperation = {
          scenarioId: route.scenarioId,
          runId,
          priceId: route.priceId,
          resource: route.resource,
          origin: route.origin,
          protocol: route.protocol ?? "x402",
          requestHash: this.requestHash(
            request.method,
            request.path,
            request.body,
          ),
        };
        if (route.a2aTaskStore) {
          call = await this.core
            .a2a()
            .prepare(
              request.body,
              operation,
              route.a2aTaskStore,
              headers,
              response.locals.a2aContext as ServerCallContext | undefined,
            );
          if (!call) {
            next();
            return;
          }
        }
        const protocol = this.core.protocol(operation.protocol);
        let credential: unknown;
        try {
          credential = this.core.presentedCredential(
            operation.protocol,
            headers,
          );
        } catch (error) {
          throw new InvalidCredentialError(
            error instanceof Error ? error.message : "invalid credential",
          );
        }
        if (call && credential !== undefined)
          throw new InvalidCredentialError(
            "message credentials must use protocol metadata",
          );
        operation.credentialPayload =
          call instanceof A2APaymentCall
            ? call.credential
            : call
              ? this.core.presentedMcpCredential(operation.protocol, call.meta)
              : credential;
        operation.requestHash = this.requestHash(
          request.method,
          request.path,
          call?.canonicalBody ?? request.body,
        );
        let outcome;
        try {
          outcome = await this.core.protect(operation, async (verification) => {
            response.locals.agentvaultVerification = verification;
            if (call instanceof A2APaymentCall) {
              const replay = await this.core
                .a2a()
                .executing(call, verification);
              if (replay) {
                captured = this.captureResponse(response);
                response.json({ jsonrpc: "2.0", id: call.id, result: replay });
                body = await captured.completed;
                return (
                  replay.metadata?.["agentvault.payment.execution_accepted"] ===
                    true || replay.status.state === "completed"
                );
              }
            }
            if (call) request.body = Buffer.from(call.canonicalBody);
            captured = this.captureResponse(response);
            next();
            body = await captured.completed;
            return this.accepted(response, call, body);
          });
        } catch (error) {
          if (error instanceof InvalidPaymentError) {
            if (call)
              await this.sendMcpChallenge(
                response,
                call,
                error.challenge,
                true,
              );
            else this.sendHttpChallenge(response, protocol, error.challenge);
            return;
          }
          throw error;
        }
        if (outcome.outcome === "payment_required") {
          if (call)
            await this.sendMcpChallenge(
              response,
              call,
              outcome.challenge,
              false,
            );
          else this.sendHttpChallenge(response, protocol, outcome.challenge);
          return;
        }
        if (!captured)
          throw new Error("business execution returned no captured response");
        captured.restore();
        response.removeHeader("content-length");
        if (outcome.outcome === "execution_failed") {
          captured.commit(body);
          return;
        }
        response.locals.agentvaultPayment = outcome.payment;
        if (call) {
          const message = A2ACall.response(
            JSON.parse(body.toString("utf8")),
            call.id,
          );
          if (call instanceof A2APaymentCall) {
            body = Buffer.from(
              JSON.stringify(
                await this.core
                  .a2a()
                  .receipt(call, message, outcome.challenge, outcome.payment),
              ),
            );
          } else {
            const result = A2ACall.object(message.result),
              meta = A2ACall.object(result._meta ?? {});
            const receipt = this.core.mcpReceipt(
              outcome.challenge,
              outcome.payment,
            );
            meta[receipt.key] = receipt.value;
            result._meta = meta;
            body = Buffer.from(JSON.stringify(message));
          }
        } else {
          for (const [key, value] of Object.entries(
            protocol.receipt(outcome.payment).headers,
          ))
            response.setHeader(key, value);
        }
        if (body.length > this.maxBodyBytes)
          throw new Error("paid response exceeds configured limit");
        captured.commit(body);
        console.info(
          JSON.stringify({
            event: "agentvault.sdk.payee.resource_released",
            runId,
            intentId: outcome.payment.intent.id,
          }),
        );
      } catch (error) {
        captured?.restore();
        for (const key of [
          "content-length",
          "content-type",
          "content-encoding",
          "transfer-encoding",
          "trailer",
        ])
          response.removeHeader(key);
        for (const name of this.core.merchantEvidenceHeaderNames())
          response.removeHeader(name);
        const status =
          error instanceof ApiError
            ? error.status
            : error instanceof InvalidCredentialError
              ? 400
              : 502;
        response
          .status(status)
          .json({
            error: {
              code:
                error instanceof ApiError
                  ? error.code
                  : error instanceof InvalidCredentialError
                    ? "PAYMENT_INVALID"
                    : "PAYMENT_EXECUTION_FAILED",
              message:
                error instanceof Error
                  ? error.message
                  : "payment execution failed",
            },
          });
      }
    };
    return (request, response, next) => {
      const active = context.active(),
        current = trace.getSpanContext(active);
      const parent =
        current && isSpanContextValid(current)
          ? active
          : new W3CTraceContextPropagator().extract(
              active,
              request.headers,
              defaultTextMapGetter,
            );
      return context.with(parent, () => handle(request, response, next));
    };
  }

  private sendHttpChallenge(
    response: import("express").Response,
    protocol: PaymentProtocol,
    challenge: PaymentChallenge,
  ): void {
    const wire = protocol.challenge(challenge);
    response.status(402).type(wire.contentType ?? "application/json");
    response.set("payment-protocol", challenge.protocol);
    response.set("payment-expires-at", String(challenge.expires_at));
    for (const [name, value] of Object.entries(wire.headers))
      response.set(name, value);
    response.send(wire.body ? Buffer.from(wire.body) : Buffer.alloc(0));
  }

  private async sendMcpChallenge(
    response: import("express").Response,
    call: McpCall | A2APaymentCall,
    challenge: PaymentChallenge,
    rejected: boolean,
  ): Promise<void> {
    const wire =
      call instanceof A2APaymentCall
        ? await this.core.a2a().challenge(call, challenge, rejected)
        : this.core.mcpPaymentRequired(challenge, rejected);
    if (call instanceof A2APaymentCall) {
      const extension = this.core.a2a().extension(challenge.protocol);
      if (extension) response.setHeader("x-a2a-extensions", extension);
    }
    response.status(200).type("application/json");
    response.set("payment-protocol", challenge.protocol);
    response.set("payment-expires-at", String(challenge.expires_at));
    response.json({
      jsonrpc: "2.0",
      id: call.id,
      ...wire,
    });
  }

  private captureResponse(response: import("express").Response): {
    completed: Promise<Buffer>;
    restore: () => void;
    commit: (body: Buffer) => void;
  } {
    const original = {
      write: response.write,
      end: response.end,
      writeHead: response.writeHead,
      flushHeaders: response.flushHeaders,
    };
    let resolve!: (value: Buffer) => void, reject!: (error: Error) => void;
    const completed = new Promise<Buffer>((ok, fail) => {
      resolve = ok;
      reject = fail;
    });
    void completed.catch(() => {});
    const chunks: Buffer[] = [];
    let size = 0,
      ended = false,
      restored = false,
      committed = false;
    const append = (chunk: unknown, encoding: unknown): void => {
      if (chunk === undefined || chunk === null) return;
      if (typeof chunk !== "string" && !(chunk instanceof Uint8Array))
        throw new Error("invalid response body");
      const value =
        typeof chunk === "string"
          ? Buffer.from(
              chunk,
              typeof encoding === "string"
                ? (encoding as BufferEncoding)
                : "utf8",
            )
          : Buffer.from(chunk);
      size += value.length;
      if (size > this.maxBodyBytes)
        throw new Error("paid response exceeds configured limit");
      chunks.push(value);
    };
    response.write = ((
      chunk: unknown,
      encoding?: unknown,
      callback?: unknown,
    ) => {
      if (
        String(response.getHeader("content-type") ?? "")
          .toLowerCase()
          .startsWith("text/event-stream")
      ) {
        reject(new Error("paid responses cannot stream"));
        return false;
      }
      try {
        append(chunk, encoding);
      } catch (error) {
        reject(error as Error);
        return false;
      }
      const done = typeof encoding === "function" ? encoding : callback;
      if (typeof done === "function") done();
      return true;
    }) as typeof response.write;
    response.end = ((
      chunk?: unknown,
      encoding?: unknown,
      callback?: unknown,
    ) => {
      try {
        if (ended) throw new Error("handler attempted a second response");
        append(chunk, encoding);
        ended = true;
        const done = typeof encoding === "function" ? encoding : callback;
        if (typeof done === "function")
          response.once("finish", () =>
            done(
              committed
                ? undefined
                : new Error("business response was not committed"),
            ),
          );
        resolve(Buffer.concat(chunks));
      } catch (error) {
        reject(error as Error);
      }
      return response;
    }) as typeof response.end;
    response.writeHead = ((
      status: number,
      messageOrHeaders?: unknown,
      values?: unknown,
    ) => {
      response.statusCode = status;
      const headers =
        typeof messageOrHeaders === "object" ? messageOrHeaders : values;
      if (Array.isArray(headers)) {
        for (let index = 0; index + 1 < headers.length; index += 2)
          response.setHeader(
            String(headers[index]),
            String(headers[index + 1]),
          );
      } else if (headers && typeof headers === "object") {
        for (const [key, value] of Object.entries(headers))
          response.setHeader(key, value as string);
      }
      if (
        String(response.getHeader("content-type") ?? "")
          .toLowerCase()
          .startsWith("text/event-stream")
      )
        reject(new Error("paid responses cannot stream"));
      return response;
    }) as typeof response.writeHead;
    response.flushHeaders = () => {
      reject(new Error("paid response cannot flush before settlement"));
    };
    const closed = () => {
      if (!ended) reject(new Error("client disconnected during execution"));
    };
    response.once("close", closed);
    const restore = () => {
      if (restored) return;
      restored = true;
      Object.assign(response, original);
      response.removeListener("close", closed);
    };
    return {
      completed,
      restore,
      commit: (body) => {
        restore();
        committed = true;
        response.send(body);
      },
    };
  }

  private async accepted(
    response: import("express").Response,
    call: McpCall | A2APaymentCall | undefined,
    body: Buffer,
  ): Promise<boolean> {
    if (this.hasMerchantEvidenceHeader(this.responseHeaders(response)))
      throw new Error("handler supplied payment headers");
    const accepted = response.statusCode >= 200 && response.statusCode < 300;
    if (!call) return accepted;
    if (
      !this.responseHeaders(response)
        .get("content-type")
        ?.toLowerCase()
        .startsWith("application/json")
    )
      throw new Error("paid message response must be application/json");
    const message = A2ACall.response(
      JSON.parse(body.toString("utf8")),
      call.id,
    );
    if (
      this.responseHeaders(response).get("content-encoding") &&
      this.responseHeaders(response).get("content-encoding") !== "identity"
    )
      throw new Error("paid message response must be unencoded");
    JSONRPCMessageSchema.parse(message);
    if (call instanceof A2APaymentCall)
      return (await this.core.a2a().accepted(call, message)) && accepted;
    if (this.core.mcpMerchantEvidence(message._meta ?? {})[1])
      throw new Error("handler supplied root payment metadata");
    if ("error" in message) return false;
    const result = A2ACall.object(message.result),
      meta = A2ACall.object(result._meta ?? {});
    if (this.core.mcpMerchantEvidence(meta)[1])
      throw new Error("handler supplied payment metadata");
    if ("isError" in result && typeof result.isError !== "boolean")
      throw new Error("invalid MCP execution result");
    return accepted && result.isError !== true;
  }

  private hasMerchantEvidenceHeader(headers: Headers): boolean {
    return this.core
      .merchantEvidenceHeaderNames()
      .some((name) => headers.has(name));
  }

  private responseHeaders(response: import("express").Response): Headers {
    const headers = new Headers();
    for (const [name, value] of Object.entries(response.getHeaders())) {
      if (Array.isArray(value)) headers.set(name, value.join(", "));
      else if (value !== undefined) headers.set(name, String(value));
    }
    return headers;
  }

  private mcpCall(body: Buffer, expected: string): McpCall | undefined {
    let value: unknown;
    try {
      value = JSON.parse(body.toString("utf8")) as unknown;
    } catch {
      return undefined;
    }
    if (
      !this.isRecord(value) ||
      value.jsonrpc !== "2.0" ||
      value.method !== "tools/call" ||
      !this.isRecord(value.params) ||
      value.params.name !== expected
    )
      return undefined;
    if (typeof value.id !== "string" && typeof value.id !== "number") {
      throw new InvalidCredentialError(
        "paid MCP tools/call requires a string or numeric JSON-RPC id",
      );
    }
    const nestedMeta = value.params._meta ?? {};
    if (!this.isRecord(nestedMeta)) {
      throw new InvalidCredentialError("MCP params._meta must be an object");
    }
    const rootMeta = value._meta ?? {};
    if (!this.isRecord(rootMeta)) {
      throw new InvalidCredentialError("JSON-RPC root _meta must be an object");
    }
    const meta: Record<string, unknown> = { ...nestedMeta };
    for (const key of this.core.mcpRootRequestMetadataKeys()) {
      if (key in rootMeta) {
        if (key in meta) {
          throw new InvalidCredentialError(
            "duplicate MCP payment credential metadata",
          );
        }
        meta[key] = rootMeta[key];
      }
    }
    const canonical = structuredClone(value);
    if (!this.isRecord(canonical.params)) {
      throw new InvalidCredentialError("MCP params must be an object");
    }
    const canonicalMeta = this.isRecord(canonical.params._meta)
      ? canonical.params._meta
      : {};
    for (const key of this.core.mcpRequestMetadataKeys())
      delete canonicalMeta[key];
    if (Object.keys(canonicalMeta).length > 0)
      canonical.params._meta = canonicalMeta;
    else delete canonical.params._meta;
    if (this.isRecord(canonical._meta)) {
      for (const key of this.core.mcpRootRequestMetadataKeys())
        delete canonical._meta[key];
      if (Object.keys(canonical._meta).length === 0) delete canonical._meta;
    }
    return {
      id: value.id,
      meta,
      canonicalBody: Buffer.from(this.canonicalJson(canonical)),
    };
  }

  private headers(request: import("express").Request): Headers {
    const paymentHeaders = new Set(
      this.core.credentialHeaderNames().map((name) => name.toLowerCase()),
    );
    const counts = new Map<string, number>();
    for (let index = 0; index < request.rawHeaders.length; index += 2) {
      const name = request.rawHeaders[index]?.toLowerCase();
      if (name && paymentHeaders.has(name))
        counts.set(name, (counts.get(name) ?? 0) + 1);
    }
    const duplicate = [...counts.entries()].find(([, count]) => count > 1)?.[0];
    if (duplicate)
      throw new InvalidCredentialError(
        `duplicate payment request header is not allowed: ${duplicate}`,
      );
    const headers = new Headers();
    for (const [name, value] of Object.entries(request.headers)) {
      if (typeof value === "string") headers.set(name, value);
      else if (Array.isArray(value)) headers.set(name, value.join(", "));
    }
    return headers;
  }

  private requestHash(method: string, path: string, body: Buffer): string {
    return createHash("sha256")
      .update("agentvault.payee.http.v1\0")
      .update(method.toUpperCase())
      .update("\0")
      .update(path)
      .update("\0")
      .update(body)
      .digest("hex");
  }

  private canonicalJson(value: unknown): string {
    if (Array.isArray(value))
      return `[${value.map((item) => this.canonicalJson(item)).join(",")}]`;
    if (this.isRecord(value)) {
      return `{${Object.keys(value)
        .sort()
        .map(
          (key) => `${JSON.stringify(key)}:${this.canonicalJson(value[key])}`,
        )
        .join(",")}}`;
    }
    const primitive = JSON.stringify(value);
    if (primitive === undefined)
      throw new Error("MCP message contains a non-JSON value");
    return primitive;
  }

  private textHeader(value: string | string[] | undefined): string | undefined {
    const result = Array.isArray(value) ? value[0] : value;
    return result?.trim() ? result : undefined;
  }

  private isRecord(value: unknown): value is Record<string, unknown> {
    return typeof value === "object" && value !== null && !Array.isArray(value);
  }
}

class InvalidCredentialError extends Error {}
