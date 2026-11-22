import 'package:app_flutter/core/timestamp_formatter.dart';
import 'package:flutter_test/flutter_test.dart';

void main() {
  test('formats a backend timestamp as a calendar date', () {
    expect(
      formatBackendTimestamp(
        '2026-11-22T14:30:00',
        style: TimestampDisplayStyle.dayMonthYear,
      ),
      '22/11/2026',
    );
  });

  test('uses the supplied fallback when a conversation date is invalid', () {
    expect(
      formatBackendTimestamp(
        'not-a-date',
        style: TimestampDisplayStyle.dayMonthYear,
        fallback: 'Unknown date',
      ),
      'Unknown date',
    );
  });
}
