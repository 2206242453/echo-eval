import { NextResponse, type NextRequest } from "next/server";
import { rejectCloudAdmin } from "@/lib/cloud-admin";

export async function middleware(request: NextRequest) {
  if (process.env.ECHO_EVAL_MODE !== "cloud") return NextResponse.next();
  const rejected = await rejectCloudAdmin(request, request.nextUrl.origin);
  if (rejected) return rejected;
  const response = NextResponse.next();
  response.headers.set("Cache-Control", "private, no-store");
  return response;
}

// The WebSocket gateway and its internal streaming handlers use device credentials.
// The upload route authenticates the admin before streaming APKs larger than the middleware buffer.
export const config = { matcher: ["/((?!ws/agent(?:/|$)|api/agent(?:/|$)|api/assistant-update/?$|_next/static|_next/image|favicon.ico).*)"] };
