"""
Delete Empty WAV Files
Scans the current directory for WAV files and deletes those containing only silence.
Silence is defined as audio with peak level at or below -115 dB.
Files are sent to the Recycle Bin, not permanently deleted.
"""

import os
import array
import math
import struct

try:
    from send2trash import send2trash
    HAS_SEND2TRASH = True
except ImportError:
    HAS_SEND2TRASH = False


DEBUG = False  # Set to True to show peak dB for each file
SILENCE_THRESHOLD_DB = -115  # Files at or below this level are considered silent

CHUNK_SIZE = 1024 * 1024  # 1MB chunks for fast reading

WAVE_FORMAT_PCM = 0x0001
WAVE_FORMAT_IEEE_FLOAT = 0x0003
WAVE_FORMAT_EXTENSIBLE = 0xFFFE
PCM_SUBFORMAT_GUID = b'\x01\x00\x00\x00\x00\x00\x10\x00\x80\x00\x00\xaa\x00\x38\x9b\x71'
FLOAT_SUBFORMAT_GUID = b'\x03\x00\x00\x00\x00\x00\x10\x00\x80\x00\x00\xaa\x00\x38\x9b\x71'


def read_wav_metadata(filepath):
    """
    Read the WAV fmt/data chunk metadata needed for sample scanning.

    Python's wave module rejects IEEE float WAV files, so this parser handles
    PCM and float RIFF/WAVE files directly.
    """
    with open(filepath, 'rb') as f:
        riff = f.read(12)
        if len(riff) != 12 or riff[:4] != b'RIFF' or riff[8:12] != b'WAVE':
            raise ValueError("not a RIFF/WAVE file")

        fmt_data = None
        data_offset = None
        data_size = None

        while True:
            chunk_header = f.read(8)
            if len(chunk_header) == 0:
                break
            if len(chunk_header) != 8:
                raise ValueError("truncated chunk header")

            chunk_id, chunk_size = struct.unpack('<4sI', chunk_header)
            chunk_data_offset = f.tell()

            if chunk_id == b'fmt ':
                fmt_data = f.read(chunk_size)
            elif chunk_id == b'data':
                data_offset = chunk_data_offset
                data_size = chunk_size
                f.seek(chunk_size, os.SEEK_CUR)
            else:
                f.seek(chunk_size, os.SEEK_CUR)

            if chunk_size % 2:
                f.seek(1, os.SEEK_CUR)

            if fmt_data is not None and data_offset is not None:
                break

        if fmt_data is None:
            raise ValueError("missing fmt chunk")
        if data_offset is None or data_size is None:
            raise ValueError("missing data chunk")
        if len(fmt_data) < 16:
            raise ValueError("invalid fmt chunk")

        audio_format, n_channels, _, _, block_align, bits_per_sample = struct.unpack(
            '<HHIIHH', fmt_data[:16]
        )

        if audio_format == WAVE_FORMAT_EXTENSIBLE:
            if len(fmt_data) < 40:
                raise ValueError("invalid extensible fmt chunk")
            subformat_guid = fmt_data[24:40]
            if subformat_guid == PCM_SUBFORMAT_GUID:
                audio_format = WAVE_FORMAT_PCM
            elif subformat_guid == FLOAT_SUBFORMAT_GUID:
                audio_format = WAVE_FORMAT_IEEE_FLOAT

        if n_channels <= 0:
            raise ValueError("invalid channel count")
        if bits_per_sample % 8 != 0:
            raise ValueError(f"unsupported bits per sample: {bits_per_sample}")

        sample_width = bits_per_sample // 8
        if block_align == 0:
            block_align = n_channels * sample_width

        return {
            'audio_format': audio_format,
            'n_channels': n_channels,
            'sample_width': sample_width,
            'block_align': block_align,
            'data_offset': data_offset,
            'data_size': data_size,
        }


def get_sample_reader(metadata):
    audio_format = metadata['audio_format']
    sample_width = metadata['sample_width']

    if audio_format == WAVE_FORMAT_IEEE_FLOAT and sample_width == 4:
        return {
            'typecode': 'f',
            'max_val': 1.0,
            'center': 0,
            'is_float': True,
        }

    if audio_format != WAVE_FORMAT_PCM:
        print(f"  Unsupported WAV format: {audio_format}")
        return None

    if sample_width == 1:
        # 8-bit unsigned PCM
        return {'typecode': 'B', 'max_val': 127, 'center': 128, 'is_float': False}
    if sample_width == 2:
        return {'typecode': 'h', 'max_val': 32767, 'center': 0, 'is_float': False}
    if sample_width == 3:
        return {'typecode': None, 'max_val': 8388607, 'center': 0, 'is_float': False}
    if sample_width == 4:
        return {'typecode': 'i', 'max_val': 2147483647, 'center': 0, 'is_float': False}

    print(f"  Unsupported sample width: {sample_width}")
    return None


def get_peak_db(filepath):
    """
    Get the peak dB level of a WAV file.

    Returns:
        (peak_db, is_true_zero) tuple where:
        - peak_db is the peak level in dB (negative value, 0 = max)
        - is_true_zero is True if all samples are exactly zero
        Returns (None, None) if the file couldn't be read
    """
    try:
        metadata = read_wav_metadata(filepath)
        reader = get_sample_reader(metadata)
        if reader is None:
            return (None, None)

        sample_width = metadata['sample_width']
        data_size = metadata['data_size']
        block_align = metadata['block_align']
        typecode = reader['typecode']
        max_val = reader['max_val']
        center = reader['center']
        is_float = reader['is_float']

        # Empty file (no frames) is considered empty
        if data_size == 0:
            return (float('-inf'), True)

        peak_amplitude = 0.0 if is_float else 0
        is_all_zero = True

        bytes_per_chunk = max(block_align, (CHUNK_SIZE // block_align) * block_align)
        bytes_read = 0

        with open(filepath, 'rb') as wav_file:
            wav_file.seek(metadata['data_offset'])

            while bytes_read < data_size:
                chunk_size = min(bytes_per_chunk, data_size - bytes_read)
                raw_data = wav_file.read(chunk_size)
                if not raw_data:
                    break

                if sample_width == 3:
                    # Handle 24-bit audio (slower path, no native array type)
                    for i in range(0, len(raw_data), 3):
                        if i + 3 <= len(raw_data):
                            b = raw_data[i:i+3]
                            val = b[0] | (b[1] << 8) | (b[2] << 16)
                            if val >= 0x800000:
                                val -= 0x1000000
                            if val != 0:
                                is_all_zero = False
                            peak_amplitude = max(peak_amplitude, abs(val))
                else:
                    # Fast path using array module (C implementation)
                    samples = array.array(typecode)
                    samples.frombytes(raw_data)

                    if is_float:
                        for sample in samples:
                            if not math.isfinite(sample):
                                return (0.0, False)
                            amplitude = abs(sample)
                            if amplitude != 0.0:
                                is_all_zero = False
                            peak_amplitude = max(peak_amplitude, amplitude)
                    elif center == 0:
                        # For signed formats, use min/max directly
                        chunk_min = min(samples)
                        chunk_max = max(samples)
                        if chunk_min != 0 or chunk_max != 0:
                            is_all_zero = False
                        peak_amplitude = max(peak_amplitude, abs(chunk_min), chunk_max)
                    else:
                        # For 8-bit unsigned, adjust for center
                        chunk_min = min(samples) - center
                        chunk_max = max(samples) - center
                        if chunk_min != 0 or chunk_max != 0:
                            is_all_zero = False
                        peak_amplitude = max(peak_amplitude, abs(chunk_min), abs(chunk_max))

                bytes_read += len(raw_data)

            # Convert to dB
            if peak_amplitude == 0:
                peak_db = float('-inf')
            else:
                peak_db = 20 * math.log10(peak_amplitude / max_val)

            return (peak_db, is_all_zero)

    except Exception as e:
        print(f"  Error processing {filepath}: {e}")
        return (None, None)


def is_silent_fast(filepath):
    """
    Fast check if a WAV file is silent (below threshold).
    Exits early on first sample exceeding the silence threshold.

    Returns:
        True if silent, False if not silent, None on error
    """
    try:
        metadata = read_wav_metadata(filepath)
        reader = get_sample_reader(metadata)
        if reader is None:
            return None

        sample_width = metadata['sample_width']
        data_size = metadata['data_size']
        block_align = metadata['block_align']
        typecode = reader['typecode']
        max_val = reader['max_val']
        center = reader['center']
        is_float = reader['is_float']

        if data_size == 0:
            return True

        # Calculate amplitude threshold from dB threshold
        threshold_amplitude = max_val * (10 ** (SILENCE_THRESHOLD_DB / 20))
        if not is_float:
            threshold_amplitude = int(threshold_amplitude)

        bytes_per_chunk = max(block_align, (CHUNK_SIZE // block_align) * block_align)
        bytes_read = 0

        with open(filepath, 'rb') as wav_file:
            wav_file.seek(metadata['data_offset'])

            while bytes_read < data_size:
                chunk_size = min(bytes_per_chunk, data_size - bytes_read)
                raw_data = wav_file.read(chunk_size)
                if not raw_data:
                    break

                if sample_width == 3:
                    # 24-bit audio
                    for i in range(0, len(raw_data), 3):
                        if i + 3 <= len(raw_data):
                            b = raw_data[i:i+3]
                            val = b[0] | (b[1] << 8) | (b[2] << 16)
                            if val >= 0x800000:
                                val -= 0x1000000
                            if abs(val) > threshold_amplitude:
                                return False
                else:
                    samples = array.array(typecode)
                    samples.frombytes(raw_data)

                    if is_float:
                        for sample in samples:
                            if not math.isfinite(sample) or abs(sample) > threshold_amplitude:
                                return False
                    elif center == 0:
                        chunk_min = min(samples)
                        chunk_max = max(samples)
                        # Early exit if any sample exceeds threshold
                        if abs(chunk_min) > threshold_amplitude or chunk_max > threshold_amplitude:
                            return False
                    else:
                        chunk_min = min(samples) - center
                        chunk_max = max(samples) - center
                        if abs(chunk_min) > threshold_amplitude or abs(chunk_max) > threshold_amplitude:
                            return False

                bytes_read += len(raw_data)

            return True

    except Exception as e:
        print(f"  Error processing {filepath}: {e}")
        return None


def is_empty_wav(filepath):
    """
    Check if a WAV file is silent.

    Returns:
        (is_silent, peak_db) tuple where:
        - is_silent is True if the file is silent, False otherwise, None on error
        - peak_db is the peak level in dB (only calculated when DEBUG is True)
    """
    if DEBUG:
        peak_db, _ = get_peak_db(filepath)
        if peak_db is None:
            return (None, None)
        is_silent = peak_db <= SILENCE_THRESHOLD_DB
        return (is_silent, peak_db)
    else:
        is_silent = is_silent_fast(filepath)
        return (is_silent, None)


def main():
    print("=" * 60)
    print("Delete Empty WAV Files")
    print("=" * 60)
    print()
    print("- Deletes WAV files with silence (peak <= -115 dB)")
    print("- Renames files ending in '_Master' to '__FULLMIX'")
    print()

    # Get current directory
    current_dir = os.getcwd()
    print(f"Scanning: {current_dir}")
    print()

    # Find all WAV files
    wav_files = [f for f in os.listdir(current_dir)
                 if f.lower().endswith('.wav') and os.path.isfile(f)]

    if not wav_files:
        print("No WAV files found in the current directory.")
        input("\nPress Enter to exit...")
        return

    print(f"Found {len(wav_files)} WAV file(s)")
    print()

    # Analyze files
    empty_files = []
    master_files = []  # Files ending in _Master.wav

    print("Analyzing files...")
    print("-" * 40)

    for filename in wav_files:
        # Check for _Master suffix
        name_without_ext = filename[:-4]  # Remove .wav
        if name_without_ext.endswith('_Master'):
            master_files.append(filename)

        is_empty, peak_db = is_empty_wav(filename)

        if DEBUG:
            # Format peak dB for display
            if peak_db is None:
                db_str = "ERROR"
            elif peak_db == float('-inf'):
                db_str = "-inf dB"
            else:
                db_str = f"{peak_db:+.1f} dB"

            if is_empty is True:
                empty_files.append(filename)
                print(f"  [EMPTY]   {db_str:>12}  {filename}")
            elif is_empty is False:
                if name_without_ext.endswith('_Master'):
                    print(f"  [MASTER]  {db_str:>12}  {filename}")
                else:
                    print(f"  [OK]      {db_str:>12}  {filename}")
        else:
            if is_empty is True:
                empty_files.append(filename)
                print(f"  [EMPTY]   {filename}")
            elif is_empty is False:
                if name_without_ext.endswith('_Master'):
                    print(f"  [MASTER]  {filename}")
                else:
                    print(f"  [OK]      {filename}")
        # If None, error was already printed

    print("-" * 40)
    print()

    # Remove empty files from master_files list (they'll be deleted anyway)
    master_files = [f for f in master_files if f not in empty_files]

    if not empty_files and not master_files:
        print("No empty WAV files or _Master files found.")
        input("\nPress Enter to exit...")
        return

    # Show what will be done
    if empty_files:
        print(f"Found {len(empty_files)} empty file(s) to delete:")
        for f in empty_files:
            print(f"  - {f}")
        print()

    if master_files:
        print(f"Found {len(master_files)} file(s) with '_Master' suffix to rename:")
        for f in master_files:
            new_name = f[:-11] + "__FULLMIX.wav"  # Replace _Master with __FULLMIX
            print(f"  - {f} -> {new_name}")
        print()

    response = input("Proceed? (y/n): ").strip().lower()

    if response != 'y':
        print("Cancelled. No changes made.")
        input("\nPress Enter to exit...")
        return

    # Send empty files to recycle bin
    print()
    deleted = 0
    if empty_files:
        for filename in empty_files:
            try:
                filepath = os.path.join(current_dir, filename)
                if HAS_SEND2TRASH:
                    send2trash(filepath)
                    print(f"  Recycled: {filename}")
                else:
                    os.remove(filename)
                    print(f"  Deleted (permanently): {filename}")
                deleted += 1
            except Exception as e:
                print(f"  Failed to delete {filename}: {e}")

    # Rename _Master files
    renamed = 0
    if master_files:
        for filename in master_files:
            try:
                new_name = filename[:-11] + "__FULLMIX.wav"  # Replace _Master with __FULLMIX
                old_path = os.path.join(current_dir, filename)
                new_path = os.path.join(current_dir, new_name)

                # Check if target already exists
                if os.path.exists(new_path):
                    print(f"  Skipped (target exists): {filename}")
                    continue

                os.rename(old_path, new_path)
                print(f"  Renamed: {filename} -> {new_name}")
                renamed += 1
            except Exception as e:
                print(f"  Failed to rename {filename}: {e}")

    print()
    if deleted > 0:
        if HAS_SEND2TRASH:
            print(f"Sent {deleted} file(s) to Recycle Bin.")
        else:
            print(f"Deleted {deleted} file(s) permanently.")
    if renamed > 0:
        print(f"Renamed {renamed} file(s).")
    input("\nPress Enter to exit...")


if __name__ == "__main__":
    main()
