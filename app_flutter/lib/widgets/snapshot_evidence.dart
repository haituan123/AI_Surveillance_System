import 'package:flutter/material.dart';

import '../core/app_localization.dart';
import '../core/api_config.dart';
import '../theme/app_tokens.dart';

class SnapshotEvidenceThumbnail extends StatelessWidget {
  const SnapshotEvidenceThumbnail({
    super.key,
    required this.snapshotUrl,
    this.width = 96,
    this.height = 64,
    this.fallback,
  });

  final String? snapshotUrl;
  final double width;
  final double height;
  final Widget? fallback;

  String? get _imageUrl {
    final value = snapshotUrl?.trim();
    if (value == null || value.isEmpty) return null;
    final uri = Uri.tryParse(value);
    if (uri != null && uri.hasScheme) return value;
    final separator = value.startsWith('/') ? '' : '/';
    return '${ApiConfig.baseUrl}$separator$value';
  }

  Widget _errorPlaceholder() => Container(
    width: width,
    height: height,
    color: AppColors.surfaceSubtle,
    alignment: Alignment.center,
    child: fallback ?? const Icon(Icons.broken_image_outlined),
  );

  @override
  Widget build(BuildContext context) {
    final imageUrl = _imageUrl;
    if (imageUrl == null) {
      return SizedBox(
        width: width,
        height: height,
        child: Center(child: fallback ?? const Icon(Icons.image_not_supported)),
      );
    }

    return Tooltip(
      message: context.tr('View snapshot evidence'),
      child: InkWell(
        onTap: () => _showEvidence(context, imageUrl),
        borderRadius: BorderRadius.circular(AppRadii.sm),
        child: Hero(
          tag: 'snapshot-evidence-$imageUrl',
          child: ClipRRect(
            borderRadius: BorderRadius.circular(AppRadii.sm),
            child: Image.network(
              imageUrl,
              width: width,
              height: height,
              fit: BoxFit.cover,
              errorBuilder: (context, error, stackTrace) => _errorPlaceholder(),
              loadingBuilder: (context, child, progress) => progress == null
                  ? child
                  : SizedBox(
                      width: width,
                      height: height,
                      child: const Center(
                        child: CircularProgressIndicator(strokeWidth: 2),
                      ),
                    ),
            ),
          ),
        ),
      ),
    );
  }

  Future<void> _showEvidence(BuildContext context, String imageUrl) {
    return showDialog<void>(
      context: context,
      builder: (context) => Dialog(
        child: ConstrainedBox(
          constraints: const BoxConstraints(maxWidth: 960, maxHeight: 720),
          child: Column(
            mainAxisSize: MainAxisSize.min,
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              Padding(
                padding: const EdgeInsets.fromLTRB(16, 10, 8, 6),
                child: Row(
                  children: [
                    const Icon(Icons.photo_camera_outlined, size: 20),
                    const SizedBox(width: 8),
                    Expanded(
                      child: Text(
                        context.tr('Snapshot evidence'),
                        style: const TextStyle(fontWeight: FontWeight.w700),
                      ),
                    ),
                    IconButton(
                      tooltip: context.tr('Close'),
                      onPressed: () => Navigator.of(context).pop(),
                      icon: const Icon(Icons.close),
                    ),
                  ],
                ),
              ),
              const Divider(height: 1),
              Flexible(
                child: InteractiveViewer(
                  minScale: 0.5,
                  maxScale: 5,
                  child: Image.network(
                    imageUrl,
                    fit: BoxFit.contain,
                    errorBuilder: (context, error, stackTrace) => Padding(
                      padding: const EdgeInsets.all(48),
                      child: _errorPlaceholder(),
                    ),
                  ),
                ),
              ),
            ],
          ),
        ),
      ),
    );
  }
}
