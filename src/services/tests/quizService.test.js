/**
 * quizService.test.js
 * generateQuiz sends the login token only when it has one.
 * fetch is stubbed — no network calls are made.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { generateQuiz } from "../quizService";

const okResponse = { ok: true, json: async () => ({ quiz: { questions: [] } }) };

describe("generateQuiz auth header", () => {
  beforeEach(() => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(okResponse));
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("sends Authorization: Bearer <token> when idToken is given", async () => {
    await generateQuiz({ notes: "some notes", idToken: "tok-123" });

    const [, options] = fetch.mock.calls[0];
    expect(options.headers.Authorization).toBe("Bearer tok-123");
  });

  it("sends no Authorization header without idToken", async () => {
    await generateQuiz({ notes: "some notes" });

    const [, options] = fetch.mock.calls[0];
    expect(options.headers).not.toHaveProperty("Authorization");
  });
});
