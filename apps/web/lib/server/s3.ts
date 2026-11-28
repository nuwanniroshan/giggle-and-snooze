import { createHash, createHmac } from "node:crypto";

export type S3Config = {
  bucket: string;
  region: string;
  prefix: string;
  accessKeyId?: string;
  secretAccessKey?: string;
  sessionToken?: string;
  endpoint?: string;
  publicBaseUrl?: string;
  forcePathStyle: boolean;
  presignExpiresSeconds: number;
  deliveryMode: "proxy" | "redirect";
};

export type S3ObjectEntry = {
  key: string;
  size: number;
  lastModified?: string;
};

export function getS3Config(): S3Config | null {
  const driver = (process.env.BOOKS_STORAGE_DRIVER || "auto")
    .trim()
    .toLowerCase();
  if (driver === "local") return null;

  const bucket = (
    process.env.AWS_S3_BUCKET ||
    process.env.S3_BOOKS_BUCKET ||
    ""
  ).trim();
  if (!bucket) return null;

  const region = (
    process.env.AWS_REGION ||
    process.env.AWS_DEFAULT_REGION ||
    "us-east-1"
  ).trim();

  const rawPrefix = (process.env.AWS_S3_PREFIX || "").trim();
  const prefix = rawPrefix
    ? `${rawPrefix.replace(/^\/+|\/+$/g, "")}/`
    : "";

  const endpoint = (process.env.AWS_S3_ENDPOINT || "").trim() || undefined;
  const publicBaseUrl =
    (
      process.env.AWS_S3_PUBLIC_URL ||
      process.env.NEXT_PUBLIC_S3_PUBLIC_URL ||
      ""
    )
      .trim()
      .replace(/\/+$/, "") || undefined;

  const forcePathStyle =
    process.env.AWS_S3_FORCE_PATH_STYLE === "true" ||
    Boolean(endpoint) ||
    bucket.includes(".");

  const expiresRaw = Number(process.env.S3_PRESIGN_EXPIRES_SECONDS || "3600");
  const presignExpiresSeconds =
    Number.isFinite(expiresRaw) && expiresRaw > 0
      ? Math.min(expiresRaw, 604800)
      : 3600;

  const deliveryMode =
    (process.env.S3_DELIVERY_MODE || "proxy").trim().toLowerCase() ===
    "redirect"
      ? "redirect"
      : "proxy";

  return {
    bucket,
    region,
    prefix,
    accessKeyId: process.env.AWS_ACCESS_KEY_ID?.trim() || undefined,
    secretAccessKey: process.env.AWS_SECRET_ACCESS_KEY?.trim() || undefined,
    sessionToken: process.env.AWS_SESSION_TOKEN?.trim() || undefined,
    endpoint,
    publicBaseUrl,
    forcePathStyle,
    presignExpiresSeconds,
    deliveryMode,
  };
}

function rfc3986Encode(value: string): string {
  return encodeURIComponent(value).replace(
    /[!'()*]/g,
    (ch) => `%${ch.charCodeAt(0).toString(16).toUpperCase()}`,
  );
}

function encodeS3Key(key: string): string {
  return key
    .replace(/^\/+/, "")
    .split("/")
    .map((segment) => rfc3986Encode(segment))
    .join("/");
}

function sha256Hex(data: string | Uint8Array): string {
  return createHash("sha256").update(data).digest("hex");
}

function hmacSha256(key: Buffer | string, data: string): Buffer {
  return createHmac("sha256", key).update(data, "utf8").digest();
}

function getSigningKey(
  secretAccessKey: string,
  dateStamp: string,
  region: string,
  service = "s3",
): Buffer {
  const kDate = hmacSha256(`AWS4${secretAccessKey}`, dateStamp);
  const kRegion = hmacSha256(kDate, region);
  const kService = hmacSha256(kRegion, service);
  return hmacSha256(kService, "aws4_request");
}

function formatAmzDates(now = new Date()): {
  amzDate: string;
  dateStamp: string;
} {
  const iso = now.toISOString().replace(/[:-]|\.\d{3}/g, "");
  return {
    amzDate: iso,
    dateStamp: iso.slice(0, 8),
  };
}

function buildS3EndpointUrl(
  config: S3Config,
  key = "",
  query: Record<string, string> = {},
): URL {
  const encodedKey = key ? encodeS3Key(key) : "";
  let baseOrigin: string;
  let canonicalPath: string;

  if (config.endpoint) {
    const ep = new URL(config.endpoint);
    baseOrigin = ep.origin;
    const basePath = ep.pathname.replace(/\/+$/, "");
    if (config.forcePathStyle) {
      canonicalPath = `${basePath}/${rfc3986Encode(config.bucket)}${
        encodedKey ? `/${encodedKey}` : ""
      }`;
    } else {
      baseOrigin = `${ep.protocol}//${config.bucket}.${ep.host}`;
      canonicalPath = `${basePath}${encodedKey ? `/${encodedKey}` : "/"}`;
    }
  } else if (config.forcePathStyle) {
    baseOrigin = `https://s3.${config.region}.amazonaws.com`;
    canonicalPath = `/${rfc3986Encode(config.bucket)}${
      encodedKey ? `/${encodedKey}` : ""
    }`;
  } else {
    baseOrigin = `https://${config.bucket}.s3.${config.region}.amazonaws.com`;
    canonicalPath = encodedKey ? `/${encodedKey}` : "/";
  }

  const url = new URL(canonicalPath || "/", baseOrigin);
  for (const [k, v] of Object.entries(query)) {
    url.searchParams.set(k, v);
  }
  return url;
}

function buildCanonicalQueryString(searchParams: URLSearchParams): string {
  const pairs: Array<[string, string]> = [];
  searchParams.forEach((value, key) => {
    pairs.push([rfc3986Encode(key), rfc3986Encode(value)]);
  });
  pairs.sort((a, b) =>
    a[0] === b[0] ? a[1].localeCompare(b[1]) : a[0].localeCompare(b[0]),
  );
  return pairs.map(([k, v]) => `${k}=${v}`).join("&");
}

export function getPublicOrPresignedS3Url(
  config: S3Config,
  key: string,
): string {
  if (config.publicBaseUrl) {
    return `${config.publicBaseUrl}/${encodeS3Key(key)}`;
  }
  if (!config.accessKeyId || !config.secretAccessKey) {
    return buildS3EndpointUrl(config, key).toString();
  }

  const { amzDate, dateStamp } = formatAmzDates();
  const credentialScope = `${dateStamp}/${config.region}/s3/aws4_request`;
  const url = buildS3EndpointUrl(config, key);

  url.searchParams.set("X-Amz-Algorithm", "AWS4-HMAC-SHA256");
  url.searchParams.set(
    "X-Amz-Credential",
    `${config.accessKeyId}/${credentialScope}`,
  );
  url.searchParams.set("X-Amz-Date", amzDate);
  url.searchParams.set("X-Amz-Expires", String(config.presignExpiresSeconds));
  if (config.sessionToken) {
    url.searchParams.set("X-Amz-Security-Token", config.sessionToken);
  }
  url.searchParams.set("X-Amz-SignedHeaders", "host");

  const canonicalQuery = buildCanonicalQueryString(url.searchParams);
  const canonicalHeaders = `host:${url.host}\n`;
  const canonicalRequest = [
    "GET",
    url.pathname,
    canonicalQuery,
    canonicalHeaders,
    "host",
    "UNSIGNED-PAYLOAD",
  ].join("\n");

  const stringToSign = [
    "AWS4-HMAC-SHA256",
    amzDate,
    credentialScope,
    sha256Hex(canonicalRequest),
  ].join("\n");

  const signingKey = getSigningKey(
    config.secretAccessKey,
    dateStamp,
    config.region,
  );
  const signature = hmacSha256(signingKey, stringToSign).toString("hex");

  return `${url.origin}${url.pathname}?${canonicalQuery}&X-Amz-Signature=${signature}`;
}

export async function s3Fetch(
  config: S3Config,
  key: string,
  options: {
    method?: "GET" | "HEAD";
    query?: Record<string, string>;
    range?: string | null;
  } = {},
): Promise<Response> {
  const method = options.method || "GET";

  if (
    !config.accessKeyId &&
    !config.secretAccessKey &&
    config.publicBaseUrl &&
    !options.query
  ) {
    const headers = new Headers();
    if (options.range) headers.set("Range", options.range);
    return fetch(`${config.publicBaseUrl}/${encodeS3Key(key)}`, {
      method,
      headers,
      cache: "no-store",
    });
  }

  const url = buildS3EndpointUrl(config, key, options.query);
  const headers = new Headers();
  if (options.range) {
    headers.set("Range", options.range);
  }

  if (config.accessKeyId && config.secretAccessKey) {
    const { amzDate, dateStamp } = formatAmzDates();
    const payloadHash = "UNSIGNED-PAYLOAD";
    const credentialScope = `${dateStamp}/${config.region}/s3/aws4_request`;

    const signedHeaderMap: Record<string, string> = {
      host: url.host,
      "x-amz-content-sha256": payloadHash,
      "x-amz-date": amzDate,
    };
    if (config.sessionToken) {
      signedHeaderMap["x-amz-security-token"] = config.sessionToken;
    }

    const sortedHeaderNames = Object.keys(signedHeaderMap).sort();
    const canonicalHeaders = sortedHeaderNames
      .map((name) => `${name}:${signedHeaderMap[name]}\n`)
      .join("");
    const signedHeaders = sortedHeaderNames.join(";");
    const canonicalQuery = buildCanonicalQueryString(url.searchParams);

    const canonicalRequest = [
      method,
      url.pathname,
      canonicalQuery,
      canonicalHeaders,
      signedHeaders,
      payloadHash,
    ].join("\n");

    const stringToSign = [
      "AWS4-HMAC-SHA256",
      amzDate,
      credentialScope,
      sha256Hex(canonicalRequest),
    ].join("\n");

    const signingKey = getSigningKey(
      config.secretAccessKey,
      dateStamp,
      config.region,
    );
    const signature = hmacSha256(signingKey, stringToSign).toString("hex");

    headers.set("x-amz-date", amzDate);
    headers.set("x-amz-content-sha256", payloadHash);
    if (config.sessionToken) {
      headers.set("x-amz-security-token", config.sessionToken);
    }
    headers.set(
      "Authorization",
      `AWS4-HMAC-SHA256 Credential=${config.accessKeyId}/${credentialScope}, SignedHeaders=${signedHeaders}, Signature=${signature}`,
    );
  }

  return fetch(url.toString(), {
    method,
    headers,
    cache: "no-store",
  });
}

function decodeXmlEntities(text: string): string {
  return text
    .replace(/&amp;/g, "&")
    .replace(/&lt;/g, "<")
    .replace(/&gt;/g, ">")
    .replace(/&quot;/g, '"')
    .replace(/&apos;/g, "'");
}

function extractXmlTag(xml: string, tag: string): string | null {
  const regex = new RegExp(`<${tag}>([\\s\\S]*?)</${tag}>`);
  const match = regex.exec(xml);
  return match ? decodeXmlEntities(match[1].trim()) : null;
}

export async function listS3Objects(
  config: S3Config,
  prefix = config.prefix,
): Promise<S3ObjectEntry[]> {
  const entries: S3ObjectEntry[] = [];
  let continuationToken: string | undefined;

  for (let page = 0; page < 20; page++) {
    const query: Record<string, string> = {
      "list-type": "2",
      "max-keys": "1000",
    };
    if (prefix) query.prefix = prefix;
    if (continuationToken) query["continuation-token"] = continuationToken;

    const response = await s3Fetch(config, "", { method: "GET", query });
    if (!response.ok) {
      throw new Error(
        `S3 ListObjectsV2 failed with HTTP ${response.status} for bucket "${config.bucket}"`,
      );
    }

    const xml = await response.text();
    const contentBlocks = xml.match(/<Contents>[\s\S]*?<\/Contents>/g) || [];
    for (const block of contentBlocks) {
      const key = extractXmlTag(block, "Key");
      if (!key) continue;
      const size = Number(extractXmlTag(block, "Size") || "0");
      const lastModified = extractXmlTag(block, "LastModified") || undefined;
      entries.push({ key, size, lastModified });
    }

    const isTruncated = extractXmlTag(xml, "IsTruncated") === "true";
    const nextToken = extractXmlTag(xml, "NextContinuationToken");
    if (isTruncated && nextToken) {
      continuationToken = nextToken;
    } else {
      break;
    }
  }

  return entries;
}

export async function getS3Json<T>(
  config: S3Config,
  key: string,
): Promise<T | null> {
  try {
    const response = await s3Fetch(config, key, { method: "GET" });
    if (!response.ok) return null;
    return (await response.json()) as T;
  } catch {
    return null;
  }
}
