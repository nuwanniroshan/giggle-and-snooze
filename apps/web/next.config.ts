import type { NextConfig } from "next";

const supabaseUrl = process.env.NEXT_PUBLIC_SUPABASE_URL
  ? new URL(process.env.NEXT_PUBLIC_SUPABASE_URL)
  : null;

const s3PublicUrl =
  process.env.AWS_S3_PUBLIC_URL || process.env.NEXT_PUBLIC_S3_PUBLIC_URL || "";

let customS3Pattern: {
  hostname: string;
  port?: string;
  protocol: "http" | "https";
} | null = null;

if (s3PublicUrl) {
  try {
    const parsed = new URL(s3PublicUrl);
    customS3Pattern = {
      hostname: parsed.hostname,
      port: parsed.port || undefined,
      protocol: parsed.protocol.replace(":", "") as "http" | "https",
    };
  } catch {
    customS3Pattern = null;
  }
}

const nextConfig: NextConfig = {
  images: {
    dangerouslyAllowLocalIP:
      supabaseUrl?.hostname === "127.0.0.1" ||
      supabaseUrl?.hostname === "localhost",
    remotePatterns: [
      {
        protocol: "https",
        hostname: "**.amazonaws.com",
      },
      {
        protocol: "https",
        hostname: "**.cloudfront.net",
      },
      {
        protocol: "https",
        hostname: "i.ytimg.com",
      },
      ...(supabaseUrl
        ? [
            {
              hostname: supabaseUrl.hostname,
              port: supabaseUrl.port,
              protocol: supabaseUrl.protocol.replace(":", "") as
                | "http"
                | "https",
            },
          ]
        : []),
      ...(customS3Pattern ? [customS3Pattern] : []),
    ],
  },
  poweredByHeader: false,
  reactCompiler: true,
  turbopack: {
    rules: {
      "*.css": {
        as: "*.css",
        loaders: ["@tailwindcss/turbopack"],
      },
    },
  },
};

export default nextConfig;
