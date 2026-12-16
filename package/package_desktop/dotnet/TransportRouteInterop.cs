using System;
using System.Linq;
using System.Runtime.InteropServices;
using System.Text.Json;

namespace Arupa;

public enum ArupaTransportRouteStatus
{
    Applied = 0,
    Deferred = 1,
    Rejected = 2,
    Unavailable = 3,
    LegacyAccepted = 4,
    OverlayPending = 5,
}

public readonly record struct ArupaTransportRouteResult(ArupaTransportRouteStatus Status, string? Code = null)
{
    public bool Accepted => Status is ArupaTransportRouteStatus.Applied
        or ArupaTransportRouteStatus.Deferred or ArupaTransportRouteStatus.LegacyAccepted;
}

public sealed partial class ArupaWebView
{
    private static readonly Lazy<bool> CheckedTransportRouteSupported =
        new(() => ArupaKernel.Supports("transport_route.checked.v1"));

    [DllImport(Interop.Dll, CallingConvention = CallingConvention.Cdecl)]
    private static extern int arupa_webview_set_transport_route_checked_v1(IntPtr view,
        [MarshalAs(UnmanagedType.LPUTF8Str)] string routeJson);

    public ArupaTransportRouteResult ApplyTransportRoute(string routeJson)
    {
        IntPtr handle = System.Threading.Volatile.Read(ref _handle);
        if (handle == IntPtr.Zero) return new(ArupaTransportRouteStatus.Unavailable);
        if (routeJson is null || routeJson.Contains('\0'))
            return new(ArupaTransportRouteStatus.Rejected, "ROUTE_JSON_INVALID");
        try
        {
            if (CheckedTransportRouteSupported.Value)
            {
                var status = arupa_webview_set_transport_route_checked_v1(handle, routeJson);
                return status switch
                {
                    0 => new(ArupaTransportRouteStatus.Applied),
                    1 => new(ArupaTransportRouteStatus.Deferred),
                    2 => new(ArupaTransportRouteStatus.Rejected, ReadTransportRouteErrorCode(ArupaKernel.LastErrorJson())),
                    _ => new(ArupaTransportRouteStatus.Unavailable, ReadTransportRouteErrorCode(ArupaKernel.LastErrorJson())),
                };
            }

            if (PreflightLegacyRoute(routeJson) is { } error) return error;
            Interop.arupa_webview_set_transport_route(handle, routeJson);
            string? diagnostic = ArupaKernel.LastErrorJson();
            string? code = ReadTransportRouteErrorCode(diagnostic);
            // Legacy kernels post accepted settings to the native UI thread. A successful
            // call only acknowledges enqueueing. Full coverage is a documented advisory.
            return string.IsNullOrEmpty(diagnostic) || code == "ROUTE_ALL_TRAFFIC_NO_SPLIT"
                ? new(ArupaTransportRouteStatus.LegacyAccepted, code)
                : new(ArupaTransportRouteStatus.Rejected, code);
        }
        catch (Exception error) when (error is EntryPointNotFoundException or DllNotFoundException or BadImageFormatException)
        {
            return new(ArupaTransportRouteStatus.Unavailable);
        }
    }

    // Some legacy diagnostics are emitted after accepting a different route. Reject those
    // inputs before calling the void API so they cannot replace the effective configuration.
    internal static ArupaTransportRouteResult? PreflightLegacyRoute(string routeJson)
    {
        if (routeJson is null || routeJson.Contains('\0'))
            return new(ArupaTransportRouteStatus.Rejected, "ROUTE_JSON_INVALID");
        try
        {
            using var document = JsonDocument.Parse(routeJson);
            var route = document.RootElement;
            if (route.ValueKind != JsonValueKind.Object)
                return new(ArupaTransportRouteStatus.Rejected, "ROUTE_JSON_INVALID");
            if (WrongType(route, "socks_endpoint", JsonValueKind.String) ||
                WrongType(route, "pac_url", JsonValueKind.String) ||
                WrongType(route, "managed_hosts", JsonValueKind.Array) ||
                WrongType(route, "bypass_hosts", JsonValueKind.Array) ||
                (route.TryGetProperty("pac_mandatory", out var mandatory)
                    && mandatory.ValueKind is not (JsonValueKind.True or JsonValueKind.False)))
                return new(ArupaTransportRouteStatus.Rejected, "ROUTE_FIELD_TYPE_INVALID");
            if (route.EnumerateObject().MoveNext() && !route.TryGetProperty("socks_endpoint", out _)
                && (!route.TryGetProperty("pac_url", out var pac) || string.IsNullOrEmpty(pac.GetString())))
                return new(ArupaTransportRouteStatus.Rejected, "ROUTE_NO_SOCKS_ENDPOINT");
            if (route.TryGetProperty("fallback", out var fallback)
                && (fallback.ValueKind != JsonValueKind.String || fallback.GetString() != "closed"))
                return new(ArupaTransportRouteStatus.Rejected, "ROUTE_FALLBACK_OPEN_UNSUPPORTED");
            if (route.TryGetProperty("managed_hosts", out var hosts)
                && hosts.EnumerateArray().Any(host => host.ValueKind != JsonValueKind.String))
                return new(ArupaTransportRouteStatus.Rejected, "ROUTE_MANAGED_HOST_INVALID");
            return null;
        }
        catch (JsonException)
        {
            return new(ArupaTransportRouteStatus.Rejected, "ROUTE_JSON_INVALID");
        }

        static bool WrongType(JsonElement route, string key, JsonValueKind expected) =>
            route.TryGetProperty(key, out var value) && value.ValueKind != expected;
    }

    private static string? ReadTransportRouteErrorCode(string? error)
    {
        if (string.IsNullOrEmpty(error)) return null;
        try
        {
            using var document = JsonDocument.Parse(error);
            if (document.RootElement.ValueKind != JsonValueKind.Object ||
                !document.RootElement.TryGetProperty("code", out var field) || field.ValueKind != JsonValueKind.String)
                return null;
            if (field.GetString() is not { Length: > 0 and <= 64 } code ||
                !code.StartsWith("ROUTE_", StringComparison.Ordinal))
                return null;
            foreach (char character in code)
                if (!char.IsAsciiLetterUpper(character) && !char.IsAsciiDigit(character) && character != '_') return null;
            return code;
        }
        catch (JsonException) { return null; }
    }
}
