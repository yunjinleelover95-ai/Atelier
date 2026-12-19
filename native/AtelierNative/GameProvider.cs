using CUE4Parse.Encryption.Aes;
using CUE4Parse.FileProvider;
using CUE4Parse.FileProvider.Objects;
using CUE4Parse.MappingsProvider.Usmap;
using CUE4Parse.UE4.Objects.Core.Misc;
using CUE4Parse.UE4.Versions;

namespace Atelier.Native;

/// <summary>
/// Opens the game's own containers only. Mods (~mods, loose files) and the Project Galacta loader
/// sit beside or below the Paks folder and would otherwise shadow pristine packages, which is how
/// a decode used to silently return someone's installed mod instead of the game asset. The only
/// exception is a mod the caller names: those are laid over the game in the order given.
/// </summary>
static class GameProvider
{
    const string GalactaLoader = "!projectgalacta_9999999_p";

    public static DefaultFileProvider Open(string paks, string aesHex, string? usmap, IReadOnlyList<string>? mods = null)
    {
        var overlays = (mods ?? []).Select(mod => Path.GetFullPath(mod)).ToArray();
        var provider = new DefaultFileProvider(paks, SearchOption.TopDirectoryOnly,
            new VersionContainer(EGame.GAME_MarvelRivals), StringComparer.OrdinalIgnoreCase);
        try
        {
            foreach (var file in new DirectoryInfo(paks).EnumerateFiles("*", SearchOption.TopDirectoryOnly))
                if ((file.Extension.Equals(".pak", StringComparison.OrdinalIgnoreCase)
                     || file.Extension.Equals(".utoc", StringComparison.OrdinalIgnoreCase))
                    && !Path.GetFileNameWithoutExtension(file.Name).Equals(GalactaLoader, StringComparison.OrdinalIgnoreCase))
                    provider.RegisterVfs(file);
            foreach (var mod in overlays)
                provider.RegisterVfs(mod);
            provider.SubmitKey(new FGuid(), new FAesKey(aesHex));
            if (overlays.Length > 0)
                provider.Mount();
            // CUE4Parse mounts containers concurrently. Its generic patch parser
            // gives Rivals' dotted build names (1.1.3962284, 1.1.3984769, ...)
            // the same priority, so completion order can select an older asset.
            // Its package-ID index also ignores read priority. Rebuild both from
            // one deterministic set before any packages are decoded, matching
            // atelier.index's filename ordering within each engine priority.
            var files = new Dictionary<string, GameFile>(StringComparer.OrdinalIgnoreCase);
            var byPath = provider.MountedVfs.ToLookup(reader => Path.GetFullPath(reader.Path), StringComparer.OrdinalIgnoreCase);
            foreach (var reader in provider.MountedVfs
                         .Where(reader => !overlays.Contains(Path.GetFullPath(reader.Path), StringComparer.OrdinalIgnoreCase))
                         .OrderBy(reader => reader.ReadOrder)
                         .ThenBy(reader => reader.Name, StringComparer.OrdinalIgnoreCase))
                foreach (var (path, file) in reader.Files)
                    files[path] = file;
            // The caller's order decides between mods. One that did not mount is an error, never a
            // silent return to the game's own asset.
            foreach (var mod in overlays)
            {
                var reader = byPath[mod].FirstOrDefault()
                    ?? throw new InvalidDataException("An installed mod could not be mounted: " + mod);
                foreach (var (path, file) in reader.Files)
                    files[GamePath(path)] = file;
            }
            provider.Files.Clear();
            // A single index gives path and package-ID lookups the same winner.
            // Leave its priority at zero so VerifyCommand can mount a mod over it.
            provider.Files.AddFiles(files);
            if (!string.IsNullOrEmpty(usmap))
                provider.MappingsContainer = new FileUsmapTypeMappingsProvider(usmap);
            return provider;
        }
        catch
        {
            provider.Dispose();
            throw;
        }
    }

    /// <summary>Whether CUE4Parse-Natives (ACL animation decompression) loaded beside the executable.</summary>
    public static bool NativesAvailable()
    {
        try { return CUE4Parse.Utils.CUE4ParseNatives.IsFeatureAvailable("ACL"); }
        catch { return false; }
    }

    /// <summary>A mod cooked in its author's own project lists Their/Content/... for the game's
    /// Marvel/Content/.... Both are /Game/ to the engine. Matches atelier/mod_sources.py.</summary>
    static string GamePath(string path)
    {
        var slash = path.IndexOf('/');
        if (slash <= 0 || !path.AsSpan(slash).StartsWith("/Content/", StringComparison.OrdinalIgnoreCase)) return path;
        var project = path[..slash];
        return project.Equals("Engine", StringComparison.OrdinalIgnoreCase)
            || project.Equals("Marvel", StringComparison.OrdinalIgnoreCase) ? path : "Marvel" + path[slash..];
    }

    /// <summary>The containers in a --mods option, lowest priority first. Windows filenames cannot contain '|'.</summary>
    public static string[] Mods(Dictionary<string, string> options) =>
        options.GetValueOrDefault("mods", "").Split('|', StringSplitOptions.RemoveEmptyEntries);

    public static Dictionary<string, string> Options(string[] args)
    {
        var options = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
        for (int i = 0; i + 1 < args.Length; i += 2)
            options[args[i].TrimStart('-')] = args[i + 1];
        return options;
    }
}
