import 'dart:convert';
import 'dart:io';
import 'package:crypto/crypto.dart';
import 'package:device_info_plus/device_info_plus.dart';
import 'package:flutter/services.dart';
import 'package:flutter_secure_storage/flutter_secure_storage.dart';
import 'package:geolocator/geolocator.dart';
import 'package:network_info_plus/network_info_plus.dart';

class DeviceTelemetry {
  final double latitude;
  final double longitude;
  final double accuracy;
  final double altitude;
  final double speed;
  final double heading;
  final int timestampMs;
  final List<Map<String, dynamic>> gpsSamples;
  final bool isMockLocation;
  final Map<String, dynamic> securityFlags;
  final String? wifiBssid;
  final String deviceFingerprint;
  final String osName;
  final String osVersion;
  final String deviceModel;

  DeviceTelemetry({
    required this.latitude,
    required this.longitude,
    required this.accuracy,
    required this.altitude,
    required this.speed,
    required this.heading,
    required this.timestampMs,
    required this.gpsSamples,
    required this.isMockLocation,
    required this.securityFlags,
    this.wifiBssid,
    required this.deviceFingerprint,
    required this.osName,
    required this.osVersion,
    required this.deviceModel,
  });
}

class SecurityChecker {
  static const _storage = FlutterSecureStorage(
    aOptions: AndroidOptions(encryptedSharedPreferences: true),
  );

  static const _fpKey = "hw_device_fingerprint_v2";
  static const _serverUrlKey = "configured_server_url";

  static Future<String?> getSavedServerUrl() async {
    return await _storage.read(key: _serverUrlKey);
  }

  static Future<void> saveServerUrl(String url) async {
    await _storage.write(key: _serverUrlKey, value: url.trim().replaceAll(RegExp(r'/+$'), ''));
  }

  static Future<String?> getDeviceToken(String employeeCode) async {
    return await _storage.read(key: "device_token_${employeeCode.toUpperCase()}") ??
        await _storage.read(key: "active_device_token");
  }

  static Future<String?> getAnySavedDeviceToken() async {
    final active = await _storage.read(key: "active_device_token");
    if (active != null && active.isNotEmpty) return active;
    final all = await _storage.readAll();
    for (final entry in all.entries) {
      if (entry.key.startsWith("device_token_") && entry.value.isNotEmpty) {
        return entry.value;
      }
    }
    return null;
  }

  static Future<void> saveDeviceToken(String employeeCode, String token) async {
    await _storage.write(key: "device_token_${employeeCode.toUpperCase()}", value: token);
    await _storage.write(key: "active_device_token", value: token);
  }

  /// Persistent hardware-derived SHA-256 fingerprint (never derived from employeeCode!)
  static Future<String> getDeviceFingerprint() async {
    final existing = await _storage.read(key: _fpKey);
    if (existing != null && existing.isNotEmpty) {
      return existing;
    }

    final deviceInfo = DeviceInfoPlugin();
    String rawSeed = "";
    if (Platform.isAndroid) {
      final android = await deviceInfo.androidInfo;
      rawSeed = "${android.id}_${android.hardware}_${android.model}_${android.brand}_${android.fingerprint}";
    } else if (Platform.isIOS) {
      final ios = await deviceInfo.iosInfo;
      rawSeed = "${ios.identifierForVendor}_${ios.utsname.machine}_${ios.model}";
    } else {
      rawSeed = "fallback_${DateTime.now().microsecondsSinceEpoch}";
    }

    final hash = sha256.convert(utf8.encode(rawSeed)).toString();
    await _storage.write(key: _fpKey, value: hash);
    return hash;
  }

  static Future<Map<String, String>> getDeviceMetadata() async {
    final deviceInfo = DeviceInfoPlugin();
    if (Platform.isAndroid) {
      final android = await deviceInfo.androidInfo;
      return {
        "os_name": "android",
        "os_version": android.version.release,
        "device_model": "${android.manufacturer} ${android.model}",
      };
    } else if (Platform.isIOS) {
      final ios = await deviceInfo.iosInfo;
      return {
        "os_name": "ios",
        "os_version": ios.systemVersion,
        "device_model": ios.model,
      };
    }
    return {"os_name": "mobile", "os_version": "1.0", "device_model": "Mobile Device"};
  }

  static bool _detectRootOrJailbreak() {
    final suspiciousPaths = Platform.isAndroid
        ? [
            '/system/app/Superuser.apk',
            '/sbin/su',
            '/system/bin/su',
            '/system/xbin/su',
            '/data/local/xbin/su',
            '/data/local/bin/su',
            '/system/sd/xbin/su',
            '/data/adb/magisk',
          ]
        : Platform.isIOS
            ? [
                '/Applications/Cydia.app',
                '/Applications/Sileo.app',
                '/Library/MobileSubstrate/MobileSubstrate.dylib',
                '/bin/bash',
                '/usr/sbin/sshd',
                '/etc/apt',
                '/private/var/lib/apt/',
              ]
            : <String>[];
    for (final p in suspiciousPaths) {
      try {
        if (File(p).existsSync() || Directory(p).existsSync()) {
          return true;
        }
      } catch (_) {}
    }
    return false;
  }

  static Future<bool> _detectEmulator() async {
    final deviceInfo = DeviceInfoPlugin();
    try {
      if (Platform.isAndroid) {
        final android = await deviceInfo.androidInfo;
        if (!android.isPhysicalDevice) return true;
        final fp = android.fingerprint.toLowerCase();
        final model = android.model.toLowerCase();
        if (fp.contains('generic') ||
            fp.contains('vbox') ||
            fp.contains('test-keys') ||
            model.contains('emulator') ||
            model.contains('android sdk built for')) {
          return true;
        }
      } else if (Platform.isIOS) {
        final ios = await deviceInfo.iosInfo;
        if (!ios.isPhysicalDevice) return true;
      }
    } catch (_) {}
    return false;
  }

  /// Requests location permission cleanly and collects multi-sample GPS + Anti-Mock + Security Flags + Wi-Fi BSSID
  static Future<DeviceTelemetry> collectTelemetry() async {
    final serviceEnabled = await Geolocator.isLocationServiceEnabled();
    if (!serviceEnabled) {
      throw Exception("خدمة الموقع (GPS) مغلقة! يرجى تفعيل الموقع من إعدادات الهاتف.");
    }

    LocationPermission permission = await Geolocator.checkPermission();
    if (permission == LocationPermission.denied) {
      permission = await Geolocator.requestPermission();
      if (permission == LocationPermission.denied) {
        throw Exception("تم رفض صلاحية الموقع! يجب السماح بالموقع لتسجيل الحضور.");
      }
    }
    if (permission == LocationPermission.deniedForever) {
      throw Exception("صلاحية الموقع مرفوضة نهائياً. افتح إعدادات التطبيق وفعّل الموقع.");
    }

    // Collect 2 sequential high-accuracy GPS readings to detect frozen/static mock GPS streams
    final pos1 = await Geolocator.getCurrentPosition(
      locationSettings: const LocationSettings(
        accuracy: LocationAccuracy.bestForNavigation,
        timeLimit: Duration(seconds: 15),
      ),
    );
    await Future.delayed(const Duration(milliseconds: 1200));
    final pos2 = await Geolocator.getCurrentPosition(
      locationSettings: const LocationSettings(
        accuracy: LocationAccuracy.bestForNavigation,
        timeLimit: Duration(seconds: 15),
      ),
    );

    final samples = <Map<String, dynamic>>[
      {
        'latitude': pos1.latitude,
        'longitude': pos1.longitude,
        'accuracy': pos1.accuracy,
        'altitude': pos1.altitude,
        'speed': pos1.speed,
        'heading': pos1.heading,
        'is_mocked': pos1.isMocked,
        'timestamp_ms': pos1.timestamp.millisecondsSinceEpoch,
      },
      {
        'latitude': pos2.latitude,
        'longitude': pos2.longitude,
        'accuracy': pos2.accuracy,
        'altitude': pos2.altitude,
        'speed': pos2.speed,
        'heading': pos2.heading,
        'is_mocked': pos2.isMocked,
        'timestamp_ms': pos2.timestamp.millisecondsSinceEpoch,
      },
    ];

    final isMock = pos1.isMocked || pos2.isMocked || pos2.accuracy <= 0;
    final isRooted = _detectRootOrJailbreak();
    final isEmulator = await _detectEmulator();

    final securityFlags = <String, dynamic>{
      'is_rooted_or_jailbroken': isRooted,
      'is_emulator': isEmulator,
      'mock_location_app_detected': isMock,
    };

    // Read serving Cell Tower ID on Android (Fake GPS apps cannot spoof physical cell towers)
    if (Platform.isAndroid) {
      try {
        const cellChannel = MethodChannel('walaahr/cell_tower');
        final cellInfo = await cellChannel.invokeMapMethod<String, dynamic>('getCellTower');
        if (cellInfo != null && cellInfo['cell_key'] != null) {
          securityFlags['cell_tower'] = cellInfo;
        }
      } catch (_) {}
    }

    String? bssid;
    try {
      final info = NetworkInfo();
      final rawBssid = await info.getWifiBSSID();
      if (rawBssid != null && rawBssid != "02:00:00:00:00:00") {
        bssid = rawBssid;
      }
    } catch (_) {
      bssid = null;
    }

    final meta = await getDeviceMetadata();
    final fp = await getDeviceFingerprint();

    return DeviceTelemetry(
      latitude: pos2.latitude,
      longitude: pos2.longitude,
      accuracy: pos2.accuracy,
      altitude: pos2.altitude,
      speed: pos2.speed,
      heading: pos2.heading,
      timestampMs: pos2.timestamp.millisecondsSinceEpoch,
      gpsSamples: samples,
      isMockLocation: isMock,
      securityFlags: securityFlags,
      wifiBssid: bssid,
      deviceFingerprint: fp,
      osName: meta["os_name"]!,
      osVersion: meta["os_version"]!,
      deviceModel: meta["device_model"]!,
    );
  }
}

