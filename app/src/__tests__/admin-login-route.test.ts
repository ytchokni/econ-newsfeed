/**
 * @jest-environment node
 */
import type { NextRequest } from "next/server";

const ADMIN_PASSWORD = "correct horse battery staple";

function makeRequest({
  password,
  ip = "203.0.113.5",
}: {
  password?: unknown;
  ip?: string;
}): NextRequest {
  return {
    json: jest.fn(async () => ({ password })),
    headers: {
      get: (name: string) =>
        name.toLowerCase() === "x-real-ip" ? ip : null,
    },
  } as unknown as NextRequest;
}

// Fresh module graph per test so the in-process login limiter starts empty.
async function loadRoute() {
  jest.resetModules();
  return import("../app/api/admin/login/route");
}

describe("admin login route rate limiting", () => {
  beforeEach(() => {
    process.env.ADMIN_PASSWORD = ADMIN_PASSWORD;
    jest.spyOn(console, "warn").mockImplementation(() => {});
  });

  afterEach(() => {
    jest.restoreAllMocks();
  });

  it("accepts the correct password and sets a session cookie", async () => {
    const { POST } = await loadRoute();
    const response = await POST(
      makeRequest({ password: ADMIN_PASSWORD, ip: "203.0.113.1" }),
    );

    expect(response.status).toBe(200);
    await expect(response.json()).resolves.toEqual({ ok: true });
    expect(response.cookies.get("admin_session")?.value).toBeTruthy();
  });

  it("rejects a wrong password with 401 while under the limit", async () => {
    const { POST } = await loadRoute();
    const response = await POST(
      makeRequest({ password: "nope", ip: "203.0.113.2" }),
    );

    expect(response.status).toBe(401);
    await expect(response.json()).resolves.toEqual({ error: "Invalid password" });
  });

  it("returns 429 with Retry-After once one IP exceeds the per-minute limit", async () => {
    const { POST } = await loadRoute();
    const ip = "203.0.113.9";

    // The first 5 guesses in the window are rejected on their merits (401),
    // not throttled.
    for (let i = 0; i < 5; i++) {
      const res = await POST(makeRequest({ password: "wrong", ip }));
      expect(res.status).toBe(401);
    }

    // The 6th is throttled before the password is even compared.
    const blocked = await POST(makeRequest({ password: "wrong", ip }));
    expect(blocked.status).toBe(429);
    expect(Number(blocked.headers.get("Retry-After"))).toBeGreaterThan(0);
    expect(blocked.headers.get("Cache-Control")).toBe("no-store");

    // A correct password from the same IP is also throttled: brute-force
    // cannot slip a late correct guess past the limit.
    const blockedCorrect = await POST(
      makeRequest({ password: ADMIN_PASSWORD, ip }),
    );
    expect(blockedCorrect.status).toBe(429);
  });

  it("counts attempts per IP, so one IP's limit does not block another", async () => {
    const { POST } = await loadRoute();

    for (let i = 0; i < 6; i++) {
      await POST(makeRequest({ password: "wrong", ip: "198.51.100.1" }));
    }

    const other = await POST(
      makeRequest({ password: ADMIN_PASSWORD, ip: "198.51.100.2" }),
    );
    expect(other.status).toBe(200);
  });

  it("does not spend the limit on malformed (empty-password) requests", async () => {
    const { POST } = await loadRoute();
    const ip = "203.0.113.50";

    for (let i = 0; i < 10; i++) {
      const res = await POST(makeRequest({ password: "", ip }));
      expect(res.status).toBe(400);
    }

    const ok = await POST(makeRequest({ password: ADMIN_PASSWORD, ip }));
    expect(ok.status).toBe(200);
  });

  it("returns 500 when ADMIN_PASSWORD is not configured", async () => {
    delete process.env.ADMIN_PASSWORD;
    const { POST } = await loadRoute();
    const response = await POST(makeRequest({ password: "anything" }));

    expect(response.status).toBe(500);
  });
});
