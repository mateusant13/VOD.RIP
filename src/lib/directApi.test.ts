import { describe, expect, it } from "vitest";
import { directApiEnabled, directApiOrigin, directApiUrl } from "./directApi";

const DEV = { DEV: true, MODE: "development" } as const;
const PROD = { DEV: false, MODE: "production" } as const;
const TEST = { DEV: true, MODE: "test" } as const;
const ORIGIN = "http://127.0.0.1:7897";

describe("directApiUrl", () => {
  it("moves a backend path onto the API origin in dev", () => {
    expect(directApiUrl("/api/preview/hls/abc/master.m3u8", DEV)).toBe(
      `${ORIGIN}/api/preview/hls/abc/master.m3u8`,
    );
    // The whole media path rides on the master: variants and segments are
    // absolute paths in the playlist we serve, so hls.js resolves them against
    // this origin too.
    expect(directApiUrl("/api/preview/hls/abc/resource?id=seg1", DEV)).toBe(
      `${ORIGIN}/api/preview/hls/abc/resource?id=seg1`,
    );
  });

  it("is the identity in a production build", () => {
    expect(directApiUrl("/api/preview/live", PROD)).toBe("/api/preview/live");
    expect(directApiEnabled(PROD)).toBe(false);
  });

  it("stays out of the way of the test runner so URL assertions are unchanged", () => {
    expect(directApiUrl("/api/preview/live", TEST)).toBe("/api/preview/live");
    expect(directApiEnabled(TEST)).toBe(false);
  });

  it("leaves absolute, protocol-relative and non-api URLs alone", () => {
    for (const url of [
      "http://127.0.0.1:7897/api/preview/live",
      "https://cdn.example/seg.ts",
      "//cdn.example/seg.ts",
      "blob:http://localhost:5173/xyz",
      "data:application/vnd.apple.mpegurl;base64,AAAA",
      "/assets/logo.png",
      "/",
    ]) {
      expect(directApiUrl(url, DEV)).toBe(url);
    }
  });

  it("honours an explicit origin and strips its trailing slashes", () => {
    const env = { DEV: true, MODE: "development", VITE_DIRECT_API_ORIGIN: "http://127.0.0.1:9999//" };
    expect(directApiOrigin(env)).toBe("http://127.0.0.1:9999");
    expect(directApiUrl("/api/health", env)).toBe("http://127.0.0.1:9999/api/health");
  });

  it("can be switched off for an A/B arm with VITE_DIRECT_API_ORIGIN=0", () => {
    const env = { DEV: true, MODE: "development", VITE_DIRECT_API_ORIGIN: "0" };
    expect(directApiEnabled(env)).toBe(false);
    expect(directApiUrl("/api/preview/live", env)).toBe("/api/preview/live");
  });

  it("returns an empty string for a missing URL instead of 'undefined'", () => {
    expect(directApiUrl(null, DEV)).toBe("");
    expect(directApiUrl(undefined, DEV)).toBe("");
  });
});
