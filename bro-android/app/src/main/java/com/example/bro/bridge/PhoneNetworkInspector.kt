package com.example.bro.bridge

import android.Manifest
import android.content.Context
import android.content.pm.PackageManager
import android.net.ConnectivityManager
import android.net.NetworkCapabilities
import android.net.wifi.WifiManager
import androidx.core.content.ContextCompat
import org.json.JSONArray
import org.json.JSONObject
import java.net.Inet4Address
import java.net.NetworkInterface

/**
 * Inspects phone Wi-Fi IP/gateway/DNS/SSID, Tailscale tun0 IP, and nearby Wi-Fi networks.
 */
object PhoneNetworkInspector {

    @Suppress("DEPRECATION")
    fun inspect(context: Context): JSONObject {
        val appCtx = context.applicationContext
        val cm = appCtx.getSystemService(Context.CONNECTIVITY_SERVICE) as? ConnectivityManager
        val wm = appCtx.getSystemService(Context.WIFI_SERVICE) as? WifiManager

        var wifiIpv4 = ""
        var wifiPrefix = 0
        var wifiIpv6 = ""
        var gateway = ""
        val dnsList = JSONArray()

        if (cm != null) {
            for (net in cm.allNetworks) {
                val caps = cm.getNetworkCapabilities(net) ?: continue
                if (caps.hasTransport(NetworkCapabilities.TRANSPORT_WIFI)) {
                    val lp = cm.getLinkProperties(net) ?: continue
                    for (la in lp.linkAddresses) {
                        val addr = la.address
                        if (addr is Inet4Address && wifiIpv4.isBlank()) {
                            wifiIpv4 = addr.hostAddress.orEmpty()
                            wifiPrefix = la.prefixLength
                        } else if (addr !is Inet4Address && wifiIpv6.isBlank() && !addr.isLoopbackAddress) {
                            wifiIpv6 = addr.hostAddress.orEmpty()
                        }
                    }
                    for (rt in lp.routes) {
                        if (rt.isDefaultRoute && rt.gateway != null) {
                            gateway = rt.gateway?.hostAddress.orEmpty()
                            break
                        }
                    }
                    for (d in lp.dnsServers) {
                        d.hostAddress?.let { dnsList.put(it) }
                    }
                    break
                }
            }
        }

        var tailscaleIp = ""
        runCatching {
            val ifaces = NetworkInterface.getNetworkInterfaces()
            while (ifaces != null && ifaces.hasMoreElements()) {
                val iface = ifaces.nextElement()
                if (iface.name.startsWith("tun")) {
                    val addrs = iface.inetAddresses
                    while (addrs.hasMoreElements()) {
                        val a = addrs.nextElement()
                        if (a is Inet4Address && !a.isLoopbackAddress) {
                            tailscaleIp = a.hostAddress.orEmpty()
                            break
                        }
                    }
                }
                if (tailscaleIp.isNotBlank()) break
            }
        }

        val hasFineLoc = ContextCompat.checkSelfPermission(
            appCtx, Manifest.permission.ACCESS_FINE_LOCATION
        ) == PackageManager.PERMISSION_GRANTED

        var ssid = ""
        var bssid = ""
        var rssi = 0
        var linkSpeedMbps = 0
        val nearby = JSONArray()

        if (wm != null) {
            runCatching {
                val info = wm.connectionInfo
                if (info != null) {
                    ssid = info.ssid?.trim('"').orEmpty()
                    bssid = info.bssid.orEmpty()
                    rssi = info.rssi
                    linkSpeedMbps = info.linkSpeed
                }
            }
            if (hasFineLoc) {
                runCatching {
                    val scans = wm.scanResults.orEmpty()
                        .filter { !it.SSID.isNullOrBlank() }
                        .sortedByDescending { it.level }
                        .take(10)
                    for (sr in scans) {
                        nearby.put(
                            JSONObject().apply {
                                put("ssid", sr.SSID)
                                put("bssid", sr.BSSID.orEmpty())
                                put("rssi", sr.level)
                                put("freq_mhz", sr.frequency)
                            }
                        )
                    }
                }
            }
        }

        return JSONObject().apply {
            put("wifi_ipv4", wifiIpv4)
            put("subnet_prefix", wifiPrefix)
            put("wifi_ipv6", wifiIpv6)
            put("gateway", gateway)
            put("dns", dnsList)
            put("tailscale_ip", tailscaleIp)
            put("ssid", ssid)
            put("bssid", bssid)
            put("rssi_dbm", rssi)
            put("link_speed_mbps", linkSpeedMbps)
            put("location_permission_granted", hasFineLoc)
            put("nearby_networks", nearby)
        }
    }
}
