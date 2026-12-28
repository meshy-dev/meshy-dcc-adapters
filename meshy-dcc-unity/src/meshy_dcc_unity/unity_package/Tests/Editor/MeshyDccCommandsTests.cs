using System;
using System.Collections;
using System.IO;
using System.Linq;
using System.Reflection;
using Newtonsoft.Json.Linq;
using NUnit.Framework;
using UnityEditor;
using UnityEditor.SceneManagement;
using UnityEngine;
using UnityEngine.TestTools;

namespace MeshyDcc.Unity.Tests
{
    public sealed class MeshyDccCommandsTests
    {
        private const int MaxJobPollFrames = 600;
        private const string SourceWriteGate = "MESHY_DCC_UNITY_ALLOW_SOURCE_WRITES";
        private string originalJobStore;
        private string originalSourceWriteGate;
        private EditorBuildSettingsScene[] originalBuildScenes;

        [SetUp]
        public void SetUp()
        {
            originalSourceWriteGate = Environment.GetEnvironmentVariable(SourceWriteGate);
            originalBuildScenes = EditorBuildSettings.scenes;
            originalJobStore = SessionState.GetString(MeshyDccJobs.SessionStateKey, string.Empty);
            SessionState.EraseString(MeshyDccJobs.SessionStateKey);
            EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
        }

        [TearDown]
        public void TearDown()
        {
            Environment.SetEnvironmentVariable(SourceWriteGate, originalSourceWriteGate);
            EditorBuildSettings.scenes = originalBuildScenes;
            if (string.IsNullOrEmpty(originalJobStore))
            {
                SessionState.EraseString(MeshyDccJobs.SessionStateKey);
            }
            else
            {
                SessionState.SetString(MeshyDccJobs.SessionStateKey, originalJobStore);
            }
            EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
            if (AssetDatabase.IsValidFolder("Assets/MeshyDccJobTests"))
            {
                AssetDatabase.DeleteAsset("Assets/MeshyDccJobTests");
            }
            else
            {
                var testDirectory = Path.Combine(Application.dataPath, "MeshyDccJobTests");
                if (Directory.Exists(testDirectory))
                {
                    Directory.Delete(testDirectory, true);
                }
            }
            AssetDatabase.Refresh(ImportAssetOptions.ForceSynchronousImport);
        }

        [Test]
        public void CreateTransformAndInspectSceneRoundTrips()
        {
            var created = MeshyDccCommands.Execute(
                "scene.create_game_object",
                new JObject { ["name"] = "CI Probe" });
            var instanceIdToken = created["instance_id"];
            var instanceId = instanceIdToken.ToString();
#if UNITY_6000_5_OR_NEWER
            Assert.That(instanceIdToken.Type, Is.EqualTo(JTokenType.String));
#else
            Assert.That(instanceIdToken.Type, Is.EqualTo(JTokenType.Integer));
#endif

            MeshyDccCommands.Execute(
                "scene.set_transform",
                new JObject
                {
                    ["instance_id"] = instanceIdToken.DeepClone(),
                    ["position"] = new JArray(1, 2, 3),
                });

            var gameObject = MeshyDccObjectIdentity.Resolve(instanceId) as GameObject;
            Assert.That(gameObject, Is.Not.Null);
            Assert.That(gameObject.transform.position, Is.EqualTo(new Vector3(1, 2, 3)));

            var snapshot = MeshyDccCommands.Execute(
                "scene.inspect",
                new JObject { ["max_nodes"] = 10 });
            var roots = (JArray)snapshot["roots"];
            Assert.That(roots, Has.Count.EqualTo(1));
            Assert.That((string)roots[0]["name"], Is.EqualTo("CI Probe"));
            Assert.That((bool)snapshot["truncated"], Is.False);

            Assert.That(
                () => MeshyDccCommands.Execute(
                    "scene.set_transform",
                    new JObject
                    {
                        ["instance_id"] = "1e3",
                        ["position"] = new JArray(0, 0, 0),
                    }),
                Throws.TypeOf<InvalidOperationException>()
                    .With.Message.EqualTo("instance_id is not a valid Unity object ID."));
        }

        [Test]
        public void CreateGameObjectCanBeUndone()
        {
            var created = MeshyDccCommands.Execute(
                "scene.create_game_object",
                new JObject { ["name"] = "Undo Probe" });
            var instanceId = created["instance_id"].ToString();

            Undo.PerformUndo();

            Assert.That(MeshyDccObjectIdentity.Resolve(instanceId), Is.Null);
        }

        [Test]
        public void InspectSceneRejectsOutOfRangeNodeLimit()
        {
            Assert.That(
                () => MeshyDccCommands.Execute(
                    "scene.inspect",
                    new JObject { ["max_nodes"] = 0 }),
                Throws.TypeOf<InvalidOperationException>()
                    .With.Message.EqualTo("max_nodes must be between 1 and 5000."));
        }

        [Test]
        public void TextAssetWritesRequireTheOperatorGateAndBoundedAssetPath()
        {
            Environment.SetEnvironmentVariable(SourceWriteGate, null);
            Assert.That(
                () => MeshyDccCommands.Execute(
                    "assets.upsert_text",
                    new JObject
                    {
                        ["request_id"] = Guid.NewGuid().ToString("D"),
                        ["path"] = "Assets/MeshyDccJobTests/Probe.cs",
                        ["content"] = "class Probe {}",
                        ["expected_sha256"] = "absent",
                    }),
                Throws.TypeOf<InvalidOperationException>()
                    .With.Message.Contains("MESHY_DCC_UNITY_ALLOW_SOURCE_WRITES=1"));

            Assert.That(
                () => MeshyDccCommands.Execute(
                    "assets.read_text",
                    new JObject { ["path"] = "Assets/../ProjectSettings/ProjectVersion.txt" }),
                Throws.TypeOf<InvalidOperationException>());

            var testDirectory = Path.Combine(Application.dataPath, "MeshyDccJobTests");
            Directory.CreateDirectory(testDirectory);
            File.WriteAllText(Path.Combine(testDirectory, "Control.txt"), "unsafe\0text");
            Assert.That(
                () => MeshyDccCommands.Execute(
                    "assets.read_text",
                    new JObject { ["path"] = "Assets/MeshyDccJobTests/Control.txt" }),
                Throws.TypeOf<InvalidOperationException>()
                    .With.Message.Contains("control characters"));
        }

        [Test]
        public void HostPingProvesTheEditorUpdateLoopIsDispatching()
        {
            var result = MeshyDccCommands.Execute("host.ping", new JObject());

            Assert.That((bool)result["host_dispatch_ready"], Is.True);
        }

        [Test]
        public void ConfigureSpriteImporterUsesTypedProjectScopedSettings()
        {
            const string assetPath = "Assets/MeshyDccJobTests/FrostSpear.png";
            var directory = Path.Combine(Application.dataPath, "MeshyDccJobTests");
            Directory.CreateDirectory(directory);
            var texture = new Texture2D(2, 2, TextureFormat.RGBA32, false);
            texture.SetPixels(new[] { Color.clear, Color.white, Color.white, Color.clear });
            texture.Apply();
            File.WriteAllBytes(Path.Combine(directory, "FrostSpear.png"), texture.EncodeToPNG());
            UnityEngine.Object.DestroyImmediate(texture);

            var result = MeshyDccCommands.Execute(
                "assets.configure_sprite",
                new JObject
                {
                    ["path"] = assetPath,
                    ["pixels_per_unit"] = 128,
                    ["filter_mode"] = "point",
                });

            var importer = AssetImporter.GetAtPath(assetPath) as TextureImporter;
            Assert.That(importer, Is.Not.Null);
            Assert.That(importer.textureType, Is.EqualTo(TextureImporterType.Sprite));
            Assert.That(importer.spriteImportMode, Is.EqualTo(SpriteImportMode.Single));
            Assert.That(importer.spritePixelsPerUnit, Is.EqualTo(128));
            Assert.That(importer.mipmapEnabled, Is.False);
            Assert.That(importer.alphaIsTransparency, Is.True);
            Assert.That(importer.wrapMode, Is.EqualTo(TextureWrapMode.Clamp));
            Assert.That(importer.filterMode, Is.EqualTo(FilterMode.Point));
            Assert.That((bool)result["configured"], Is.True);
            Assert.That((string)result["path"], Is.EqualTo(assetPath));
            Assert.That((string)result["filter_mode"], Is.EqualTo("point"));

            Assert.That(
                () => MeshyDccCommands.Execute(
                    "assets.configure_sprite",
                    new JObject { ["path"] = "Assets/../ProjectSettings/icon.png" }),
                Throws.TypeOf<InvalidOperationException>());
            Assert.That(
                () => MeshyDccCommands.Execute(
                    "assets.configure_sprite",
                    new JObject { ["path"] = "Assets/MeshyDccJobTests/Probe.jpg" }),
                Throws.TypeOf<InvalidOperationException>());
            Assert.That(
                () => MeshyDccCommands.Execute(
                    "assets.configure_sprite",
                    new JObject
                    {
                        ["path"] = assetPath,
                        ["pixels_per_unit"] = 0,
                    }),
                Throws.TypeOf<InvalidOperationException>());
            Assert.That(
                () => MeshyDccCommands.Execute(
                    "assets.configure_sprite",
                    new JObject
                    {
                        ["path"] = assetPath,
                        ["filter_mode"] = "trilinear",
                    }),
                Throws.TypeOf<InvalidOperationException>());
        }

#if UNITY_2022_2_OR_NEWER
        [Test]
        public void ModelUnityCouldNotReadIsToldApartFromOneWithoutGeometry()
        {
            var folder = Path.Combine(Application.dataPath, "MeshyDccJobTests");
            Directory.CreateDirectory(folder);
            File.WriteAllText(Path.Combine(folder, "Damaged.fbx"), "Kaydara FBX Binary  \0\u001a\0");
            File.WriteAllText(Path.Combine(folder, "Empty.obj"), "# nothing here\n");
            LogAssert.ignoreFailingMessages = true;

            var damaged = Assert.Throws<InvalidOperationException>(() => MeshyDccHandoff.Model(
                new JObject { ["path"] = "Assets/MeshyDccJobTests/Damaged.fbx" }, true));
            var empty = Assert.Throws<InvalidOperationException>(() => MeshyDccHandoff.Model(
                new JObject { ["path"] = "Assets/MeshyDccJobTests/Empty.obj" }, true));

            StringAssert.StartsWith("Unity's import log reports an error: ", damaged.Message);
            StringAssert.DoesNotContain(Application.dataPath, damaged.Message);
            Assert.AreEqual("Imported asset contains no geometry.", empty.Message);
        }
#endif

        [Test]
        public void JobSubmissionRejectsUnknownInputsUtf8OverflowAndConcurrency()
        {
            Environment.SetEnvironmentVariable(SourceWriteGate, "1");
            var requestId = Guid.NewGuid().ToString("D");
            var write = new JObject
            {
                ["request_id"] = requestId,
                ["path"] = "Assets/MeshyDccJobTests/Probe.txt",
                ["content"] = "text",
                ["expected_sha256"] = "absent",
                ["extra"] = true,
            };
            Assert.That(
                () => MeshyDccCommands.Execute("assets.upsert_text", write),
                Throws.TypeOf<InvalidOperationException>()
                    .With.Message.Contains("Unexpected parameter"));

            write.Remove("extra");
            write["content"] = "unsafe\0text";
            Assert.That(
                () => MeshyDccCommands.Execute("assets.upsert_text", write),
                Throws.TypeOf<InvalidOperationException>()
                    .With.Message.Contains("control characters"));

            write["content"] = new string('\u00e9', 131073);
            Assert.That(
                () => MeshyDccCommands.Execute("assets.upsert_text", write),
                Throws.TypeOf<InvalidOperationException>()
                    .With.Message.Contains("256 KiB"));

            write["content"] = "text";
            MeshyDccCommands.Execute("assets.upsert_text", write);
            Assert.That(
                () => MeshyDccCommands.Execute(
                    "project.refresh_and_compile",
                    new JObject { ["request_id"] = Guid.NewGuid().ToString("D") }),
                Throws.TypeOf<InvalidOperationException>()
                    .With.Message.Contains("queued or running"));
        }

        [Test]
        public void AndroidBuildSubmissionAcceptsOnlyTypedArtifactKinds()
        {
            Assert.That(
                () => MeshyDccCommands.Execute(
                    "project.build_android_player",
                    new JObject
                    {
                        ["request_id"] = Guid.NewGuid().ToString("D"),
                        ["artifact_kind"] = "zip",
                    }),
                Throws.TypeOf<InvalidOperationException>()
                    .With.Message.Contains("apk or aab"));

            var requestId = Guid.NewGuid().ToString("D");
            var submitted = MeshyDccCommands.Execute(
                "project.build_android_player",
                new JObject
                {
                    ["request_id"] = requestId,
                    ["artifact_kind"] = "apk",
                });

            Assert.That((string)submitted["request_id"], Is.EqualTo(requestId));
            Assert.That((string)submitted["kind"], Is.EqualTo("project.build_android_player"));
            Assert.That((string)submitted["state"], Is.EqualTo("queued"));
        }

        [Test]
        public void JobStoreParsingPreservesRoundTripUtcTimestampsAsStrings()
        {
            var timestamp = DateTime.UtcNow.ToString("O");
            var serialized = new JObject
            {
                ["jobs"] = new JArray
                {
                    new JObject
                    {
                        ["created_at_utc"] = timestamp,
                        ["updated_at_utc"] = timestamp,
                    },
                },
            }.ToString(Newtonsoft.Json.Formatting.None);

            var parsed = MeshyDccJobs.ParseStore(serialized);
            var job = (JObject)((JArray)parsed["jobs"])[0];

            Assert.That(job["created_at_utc"].Type, Is.EqualTo(JTokenType.String));
            Assert.That((string)job["created_at_utc"], Is.EqualTo(timestamp));
            Assert.That(job["updated_at_utc"].Type, Is.EqualTo(JTokenType.String));
        }

        [Test]
        public void TestRunnerParametersAreBoundedAndCanonical()
        {
            var normalized = MeshyDccTestRunner.NormalizeParameters(new JObject
            {
                ["request_id"] = "778e72dd-e536-4ff8-aad0-9b752ab61c3b",
                ["test_mode"] = "edit_mode",
                ["test_names"] = new JArray("Z.Tests.Last", "A.Tests.First", "A.Tests.First"),
            });

            Assert.That((string)normalized["test_mode"], Is.EqualTo("edit_mode"));
            Assert.That(
                ((JArray)normalized["test_names"]).Values<string>(),
                Is.EqualTo(new[] { "A.Tests.First", "Z.Tests.Last" }));

            Assert.That(
                () => MeshyDccTestRunner.NormalizeParameters(new JObject
                {
                    ["request_id"] = Guid.NewGuid().ToString("D"),
                    ["test_mode"] = "batch_mode",
                }),
                Throws.TypeOf<InvalidOperationException>()
                    .With.Message.Contains("edit_mode or play_mode"));

            var tooMany = new JArray();
            for (var index = 0; index < 129; index++)
            {
                tooMany.Add("Tests.Case" + index);
            }
            Assert.That(
                () => MeshyDccTestRunner.NormalizeParameters(new JObject
                {
                    ["request_id"] = Guid.NewGuid().ToString("D"),
                    ["test_mode"] = "edit_mode",
                    ["test_names"] = tooMany,
                }),
                Throws.TypeOf<InvalidOperationException>()
                    .With.Message.Contains("at most 128"));
        }

        [Test]
        public void UnityTestFrameworkReflectionContractIsAvailable()
        {
            Assert.That(
                () => MeshyDccTestFrameworkBridge.ValidateContract(),
                Throws.Nothing);
        }

        [Test]
        public void TestRunnerCallbackCanBeRehydratedAndReleasedByRequestId()
        {
            var requestId = Guid.NewGuid().ToString("D");
            var reportPath = Path.Combine(
                Path.GetDirectoryName(Application.dataPath) ?? string.Empty,
                "Library",
                "MeshyDccCallbackProbe-" + requestId + ".xml");

            try
            {
                MeshyDccTestFrameworkBridge.EnsureCallback(requestId, reportPath);
                MeshyDccTestFrameworkBridge.EnsureCallback(requestId, reportPath);
                Assert.That(
                    MeshyDccTestFrameworkBridge.IsCallbackRegistered(requestId),
                    Is.True);
            }
            finally
            {
                MeshyDccTestFrameworkBridge.ReleaseCallback(requestId, reportPath);
            }

            Assert.That(
                MeshyDccTestFrameworkBridge.IsCallbackRegistered(requestId),
                Is.False);
        }

        [Test]
        public void WaitingForTestsKeepsOneRunnerObjectAndReleaseRemovesIt()
        {
            var requestId = Guid.NewGuid().ToString("D");
            var reportPath = Path.Combine("Library", "MeshyDccCallbackProbe-" + requestId + ".xml");
            var before = RunnerObjects();

            try
            {
                // An Editor waiting for a test run does this on every update.
                for (var update = 0; update < 5; update++)
                {
                    MeshyDccTestFrameworkBridge.EnsureCallback(requestId, reportPath);
                }
                Assert.That(RunnerObjects(), Is.LessThanOrEqualTo(before + 1));
            }
            finally
            {
                MeshyDccTestFrameworkBridge.ReleaseCallback(requestId, reportPath);
            }

            Assert.That(RunnerObjects(), Is.LessThanOrEqualTo(before));
        }

        [Test]
        public void NothingOfATestRunSurvivesAScriptReload()
        {
            var requestId = Guid.NewGuid().ToString("D");
            var reportPath = Path.Combine("Library", "MeshyDccCallbackProbe-" + requestId + ".xml");
            var before = RunnerObjects();

            // What beforeAssemblyReload does: Unity keeps ScriptableObjects across a reload.
            MeshyDccTestFrameworkBridge.EnsureCallback(requestId, reportPath);
            MeshyDccTestFrameworkBridge.ReleaseAll();
            MeshyDccTestFrameworkBridge.ReleaseAll();

            Assert.That(MeshyDccTestFrameworkBridge.IsCallbackRegistered(requestId), Is.False);
            Assert.That(Resources.FindObjectsOfTypeAll<ScriptableObject>().Any(
                found => found.name.EndsWith(requestId, StringComparison.Ordinal)), Is.False);
            Assert.That(RunnerObjects(), Is.LessThanOrEqualTo(before));
        }

        private static int RunnerObjects()
        {
            return Resources.FindObjectsOfTypeAll<ScriptableObject>().Count(
                found => found.name.StartsWith("Meshy DCC Test Runner", StringComparison.Ordinal));
        }

        [Test]
        public void TestRunnerCallbackRegistrationKeepsOnlyActiveRequest()
        {
            var firstRequestId = Guid.NewGuid().ToString("D");
            var secondRequestId = Guid.NewGuid().ToString("D");
            var projectPath = Path.GetDirectoryName(Application.dataPath) ?? string.Empty;
            var firstReportPath = Path.Combine(
                projectPath,
                "Builds",
                "MeshyDcc",
                "Tests",
                firstRequestId,
                "results.xml");
            var secondReportPath = Path.Combine(
                projectPath,
                "Builds",
                "MeshyDcc",
                "Tests",
                secondRequestId,
                "results.xml");

            try
            {
                MeshyDccTestFrameworkBridge.EnsureCallback(firstRequestId, firstReportPath);
                MeshyDccTestFrameworkBridge.EnsureCallback(secondRequestId, secondReportPath);

                Assert.That(
                    MeshyDccTestFrameworkBridge.IsCallbackRegistered(
                        firstRequestId,
                        firstReportPath),
                    Is.False);
                Assert.That(
                    MeshyDccTestFrameworkBridge.IsCallbackRegistered(
                        secondRequestId,
                        secondReportPath),
                    Is.True);
            }
            finally
            {
                MeshyDccTestFrameworkBridge.ReleaseCallback(secondRequestId, secondReportPath);
            }
        }

        [Test]
        public void TestRunnerReportSummaryRequiresRunnableTestsAndPreservesCounts()
        {
            var projectPath = Path.GetDirectoryName(Application.dataPath) ?? string.Empty;
            var directory = Path.Combine(
                projectPath,
                "Library",
                "MeshyDccUnityTestReport-" + Guid.NewGuid().ToString("N"));
            var reportPath = Path.Combine(directory, "results.xml");
            try
            {
                Directory.CreateDirectory(directory);
                File.WriteAllText(
                    reportPath,
                    "<test-run result=\"Failed\" total=\"3\" passed=\"2\" failed=\"1\""
                    + " inconclusive=\"0\" skipped=\"0\" duration=\"1.25\" />");

                var result = MeshyDccTestRunner.SummarizeReport(reportPath);
                Assert.That((int)result["total"], Is.EqualTo(3));
                Assert.That((int)result["passed"], Is.EqualTo(2));
                Assert.That((int)result["failed"], Is.EqualTo(1));
                Assert.That((string)result["outcome"], Is.EqualTo("failed"));

                File.WriteAllText(
                    reportPath,
                    "<test-run result=\"Passed\" total=\"0\" passed=\"0\" failed=\"0\""
                    + " inconclusive=\"0\" skipped=\"0\" duration=\"0\" />");
                Assert.That(
                    () => MeshyDccTestRunner.SummarizeReport(reportPath),
                    Throws.TypeOf<InvalidOperationException>()
                        .With.Message.Contains("did not match any tests"));
            }
            finally
            {
                if (Directory.Exists(directory))
                {
                    Directory.Delete(directory, true);
                }
            }
        }

        [Test]
        public void TextAssetLimitFitsBothBridgeDirectionsAfterJsonEscaping()
        {
            Assert.That(
                MeshyDccBridge.MaxEscapedTextEnvelopeBytes,
                Is.LessThanOrEqualTo(MeshyDccBridge.MaxInboundMessageBytes));
            Assert.That(
                MeshyDccBridge.MaxEscapedTextEnvelopeBytes,
                Is.LessThanOrEqualTo(MeshyDccBridge.MaxOutboundMessageBytes));
        }

        [Test]
        public void EnabledBuildScenesMustExistAndHaveNoUnsavedOpenChanges()
        {
            var originalScenes = EditorBuildSettings.scenes;
            var testDirectory = Path.Combine(Application.dataPath, "MeshyDccJobTests");
            try
            {
                Directory.CreateDirectory(testDirectory);
                var invalidScenePath = "Assets/MeshyDccJobTests/NotAScene.txt";
                File.WriteAllText(Path.Combine(testDirectory, "NotAScene.txt"), "not a scene");
                AssetDatabase.ImportAsset(invalidScenePath);
                EditorBuildSettings.scenes = new[] { new EditorBuildSettingsScene(invalidScenePath, true) };
                Assert.That(
                    () => MeshyDccJobs.ValidateEnabledBuildScenes(),
                    Throws.TypeOf<InvalidOperationException>()
                        .With.Message.Contains("saved .unity or .scene asset"));

                var scenePath = "Assets/MeshyDccJobTests/BuildScene.unity";
                var scene = EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
                Assert.That(EditorSceneManager.SaveScene(scene, scenePath), Is.True);
                EditorBuildSettings.scenes = new[] { new EditorBuildSettingsScene(scenePath, true) };

                Assert.That(MeshyDccJobs.ValidateEnabledBuildScenes(), Is.EqualTo(new[] { scenePath }));

                new GameObject("Unsaved change");
                EditorSceneManager.MarkSceneDirty(scene);
                Assert.That(
                    () => MeshyDccJobs.ValidateEnabledBuildScenes(),
                    Throws.TypeOf<InvalidOperationException>()
                        .With.Message.Contains("unsaved changes"));
            }
            finally
            {
                EditorBuildSettings.scenes = originalScenes;
                AssetDatabase.SaveAssets();
            }
        }

        [TestCase("Assets/Scenes/Game.unity", true)]
        [TestCase("Assets/Scenes/Game.scene", true)]
        [TestCase("Assets/Scenes/Game.txt", false)]
        public void SupportedBuildSceneExtensionsMatchUnityAndTuanjie(
            string path,
            bool expected)
        {
            Assert.That(MeshyDccJobs.HasSupportedSceneExtension(path), Is.EqualTo(expected));
        }

        [Test]
        public void PngValidationRequiresARealDecodableImage()
        {
            var projectPath = Path.GetDirectoryName(Application.dataPath) ?? string.Empty;
            var directory = Path.Combine(
                projectPath,
                "Library",
                "MeshyDccUnityPng-" + Guid.NewGuid().ToString("N"));
            Directory.CreateDirectory(directory);
            var validPath = Path.Combine(directory, "valid.png");
            var fakePath = Path.Combine(directory, "fake.png");
            var texture = new Texture2D(2, 3, TextureFormat.RGBA32, false);
            try
            {
                File.WriteAllBytes(validPath, ImageConversion.EncodeToPNG(texture));
                File.WriteAllBytes(fakePath, new byte[]
                {
                    137, 80, 78, 71, 13, 10, 26, 10,
                    0, 0, 0, 13, 73, 72, 68, 82,
                    0, 0, 0, 1, 0, 0, 0, 1,
                    0, 0, 0, 0, 73, 69, 78, 68, 174, 66, 96, 130,
                });

                int width;
                int height;
                Assert.That(MeshyDccJobs.TryDecodePng(validPath, out width, out height), Is.True);
                Assert.That(width, Is.EqualTo(2));
                Assert.That(height, Is.EqualTo(3));
                Assert.That(MeshyDccJobs.TryDecodePng(fakePath, out width, out height), Is.False);
            }
            finally
            {
                UnityEngine.Object.DestroyImmediate(texture);
                Directory.Delete(directory, true);
            }
        }

        [Test]
        public void PngValidationRejectsFilesAboveTheCaptureBudgetBeforeDecode()
        {
            var projectPath = Path.GetDirectoryName(Application.dataPath) ?? string.Empty;
            var directory = Path.Combine(
                projectPath,
                "Library",
                "MeshyDccUnityOversize-" + Guid.NewGuid().ToString("N"));
            var path = Path.Combine(directory, "oversize.png");
            try
            {
                Directory.CreateDirectory(directory);
                using (var stream = new FileStream(path, FileMode.CreateNew, FileAccess.Write))
                {
                    stream.SetLength(MeshyDccJobs.MaxCaptureBytes + 1L);
                }

                int width;
                int height;
                Assert.That(MeshyDccJobs.TryDecodePng(path, out width, out height), Is.False);
            }
            finally
            {
                if (File.Exists(path))
                {
                    File.Delete(path);
                }
                if (Directory.Exists(directory))
                {
                    Directory.Delete(directory, true);
                }
            }
        }

        [Test]
        public void CaptureReaderRejectsLengthChangesAfterTheInitialCheck()
        {
            byte[] bytes;
            using (var shortened = new MemoryStream(new byte[32], false))
            {
                Assert.That(
                    MeshyDccJobs.TryReadExactCapture(shortened, 33, out bytes),
                    Is.False);
                Assert.That(bytes, Is.Null);
            }

            using (var grown = new MemoryStream(new byte[34], false))
            {
                Assert.That(
                    MeshyDccJobs.TryReadExactCapture(grown, 33, out bytes),
                    Is.False);
                Assert.That(bytes, Is.Null);
            }
        }

        [Test]
        public void CaptureReaderFailsClosedWhenTheStreamReadThrows()
        {
            byte[] bytes;
            using (var stream = new ThrowingReadStream(33))
            {
                Assert.That(
                    MeshyDccJobs.TryReadExactCapture(stream, stream.Length, out bytes),
                    Is.False);
                Assert.That(bytes, Is.Null);
            }
        }

        [Test]
        public void CaptureDimensionsAllowEightKUhdButRejectOversizedImages()
        {
            Assert.That(MeshyDccJobs.AreCaptureDimensionsAllowed(7680, 4320), Is.True);
            Assert.That(MeshyDccJobs.AreCaptureDimensionsAllowed(8193, 1), Is.False);
            Assert.That(MeshyDccJobs.AreCaptureDimensionsAllowed(8192, 4097), Is.False);
            Assert.That(MeshyDccJobs.AreCaptureDimensionsAllowed(0, 1080), Is.False);
        }

        [Test]
        public void CaptureRejectsPausedPlayModeWithAnActionableError()
        {
            var exception = Assert.Throws<InvalidOperationException>(
                () => MeshyDccJobs.EnsureCaptureCanAdvance(true, true));

            Assert.That(exception.Message, Does.Contain("Resume Play Mode"));
            Assert.That(exception.Message, Does.Contain("new request_id"));
        }

        [Test]
        public void AnIdleEditorStillPicksUpTheNextJob()
        {
            var tick = typeof(MeshyDccJobs).GetMethod("Tick", BindingFlags.NonPublic | BindingFlags.Static);
            var job = new JObject
            {
                ["request_id"] = Guid.NewGuid().ToString("D"),
                ["kind"] = "test.unknown",
                ["state"] = "succeeded",
                ["phase"] = "complete",
            };
            var store = new JObject { ["jobs"] = new JArray { job } };
            SessionState.SetString(MeshyDccJobs.SessionStateKey, store.ToString());
            tick.Invoke(null, null);
            tick.Invoke(null, null);

            job["state"] = "queued";
            SessionState.SetString(MeshyDccJobs.SessionStateKey, store.ToString());
            tick.Invoke(null, null);

            var persisted = MeshyDccJobs.ParseStore(
                SessionState.GetString(MeshyDccJobs.SessionStateKey, string.Empty));
            Assert.That((string)persisted["jobs"][0]["state"], Is.EqualTo("failed"));
        }

        [Test]
        public void PlayModeWaitingStateIsPersistedBeforeTheTransitionRequest()
        {
            var timestamp = DateTime.UtcNow.ToString("O");
            var job = new JObject
            {
                ["phase"] = "starting",
                ["updated_at_utc"] = timestamp,
            };
            var store = new JObject { ["jobs"] = new JArray { job } };
            var observedPersistedWaitingState = false;

            MeshyDccJobs.PersistPlayModeTransition(
                store,
                job,
                () =>
                {
                    var persisted = MeshyDccJobs.ParseStore(
                        SessionState.GetString(MeshyDccJobs.SessionStateKey, string.Empty));
                    var persistedJob = (JObject)((JArray)persisted["jobs"])[0];
                    observedPersistedWaitingState =
                        (string)persistedJob["phase"] == "waiting_for_play_mode";
                });

            Assert.That(observedPersistedWaitingState, Is.True);
        }

        [TestCase(false, false, false, true)]
        [TestCase(false, false, true, false)]
        [TestCase(false, true, false, false)]
        [TestCase(false, true, true, false)]
        [TestCase(true, false, false, false)]
        [TestCase(true, false, true, false)]
        [TestCase(true, true, false, false)]
        [TestCase(true, true, true, true)]
        public void PlayModeCompletionRequiresBothEditorStatesToMatchTarget(
            bool play,
            bool isPlaying,
            bool isPlayingOrWillChangePlaymode,
            bool expected)
        {
            Assert.That(
                MeshyDccJobs.IsPlayModeTransitionComplete(
                    play,
                    isPlaying,
                    isPlayingOrWillChangePlaymode),
                Is.EqualTo(expected));
        }

        [Test]
        public void CasConflictPreservesBackupWithoutOverwritingALaterExternalWrite()
        {
            var directory = Path.Combine(Application.dataPath, "MeshyDccJobTests", "CasConflict");
            Directory.CreateDirectory(directory);
            var targetPath = Path.Combine(directory, "Probe.txt");
            var temporaryPath = targetPath + ".tmp";
            var backupPath = targetPath + ".backup";
            File.WriteAllText(targetPath, "external write B\n");
            File.WriteAllText(temporaryPath, "Meshy DCC desired write\n");

            Assert.That(
                () => MeshyDccJobs.ReplaceExistingFileWithCas(
                    "Assets/MeshyDccJobTests/CasConflict/Probe.txt",
                    temporaryPath,
                    targetPath,
                    backupPath,
                    new string('0', 64),
                    () => File.WriteAllText(targetPath, "later external write C\n")),
                Throws.TypeOf<InvalidOperationException>()
                    .With.Message.Contains("preserved conflict backup"));
            Assert.That(File.ReadAllText(targetPath), Is.EqualTo("later external write C\n"));
            Assert.That(File.ReadAllText(backupPath), Is.EqualTo("external write B\n"));
        }

        [UnityTest]
        public IEnumerator TextAssetJobUsesCasAndRequestIdDeduplication()
        {
            Environment.SetEnvironmentVariable(SourceWriteGate, "1");
            var requestId = Guid.NewGuid().ToString("D");
            var parameters = new JObject
            {
                ["request_id"] = requestId,
                ["path"] = "Assets/MeshyDccJobTests/Probe.txt",
                ["content"] = "bounded text\n",
                ["expected_sha256"] = "absent",
            };

            var submitted = MeshyDccCommands.Execute("assets.upsert_text", parameters);
            Assert.That((string)submitted["state"], Is.EqualTo("queued"));

            JObject status = null;
            for (var frame = 0; frame < MaxJobPollFrames; frame++)
            {
                yield return null;
                status = MeshyDccCommands.Execute(
                    "jobs.inspect",
                    new JObject { ["request_id"] = requestId });
                if ((string)status["state"] == "succeeded")
                {
                    break;
                }
            }
            Assert.That((string)status["state"], Is.EqualTo("succeeded"));

            var read = MeshyDccCommands.Execute(
                "assets.read_text",
                new JObject { ["path"] = "Assets/MeshyDccJobTests/Probe.txt" });
            Assert.That((string)read["content"], Is.EqualTo("bounded text\n"));
            Assert.That(((string)read["sha256"]).Length, Is.EqualTo(64));

            var update = (JObject)parameters.DeepClone();
            update["request_id"] = Guid.NewGuid().ToString("D");
            update["content"] = "updated text\n";
            update["expected_sha256"] = read["sha256"].DeepClone();
            MeshyDccCommands.Execute("assets.upsert_text", update);
            for (var frame = 0; frame < MaxJobPollFrames; frame++)
            {
                yield return null;
                status = MeshyDccCommands.Execute(
                    "jobs.inspect",
                    new JObject { ["request_id"] = update["request_id"].DeepClone() });
                if ((string)status["state"] == "succeeded")
                {
                    break;
                }
            }
            Assert.That((string)status["state"], Is.EqualTo("succeeded"));
            read = MeshyDccCommands.Execute(
                "assets.read_text",
                new JObject { ["path"] = "Assets/MeshyDccJobTests/Probe.txt" });
            Assert.That((string)read["content"], Is.EqualTo("updated text\n"));

            var duplicate = MeshyDccCommands.Execute("assets.upsert_text", parameters);
            Assert.That((string)duplicate["state"], Is.EqualTo("succeeded"));

            var staleCreate = (JObject)parameters.DeepClone();
            staleCreate["request_id"] = Guid.NewGuid().ToString("D");
            var staleSubmitted = MeshyDccCommands.Execute("assets.upsert_text", staleCreate);
            Assert.That((string)staleSubmitted["state"], Is.EqualTo("queued"));
            for (var frame = 0; frame < MaxJobPollFrames; frame++)
            {
                yield return null;
                status = MeshyDccCommands.Execute(
                    "jobs.inspect",
                    new JObject { ["request_id"] = staleCreate["request_id"].DeepClone() });
                if ((string)status["state"] == "failed")
                {
                    break;
                }
            }
            Assert.That((string)status["state"], Is.EqualTo("failed"));
            Assert.That((string)status["error"], Does.Contain("CAS mismatch"));

            var changed = (JObject)parameters.DeepClone();
            changed["content"] = "different\n";
            Assert.That(
                () => MeshyDccCommands.Execute("assets.upsert_text", changed),
                Throws.TypeOf<InvalidOperationException>()
                    .With.Message.Contains("same request_id"));
        }

        [Test]
        public void BridgeGuardSkipsImportWorkerAndBatchModeProcesses()
        {
            // Every EditMode test process runs with -runTests: on Unity 2020.2+
            // the worker probe is already false, and on older Unity the flag
            // exempts test runs from the batch-mode fallback. The guard must
            // stay false here so the bridge smoke and job pumps keep working.
            Assert.That(MeshyDccBridge.IsImportWorkerOrBatchMode(), Is.False);
            // Genuine non-interactive batch processes (builds, import workers on
            // Unity versions without the worker probe) must still be skipped.
            Assert.That(MeshyDccBridge.IsBatchProcessWithoutEditorTests(true, false), Is.True);
            Assert.That(MeshyDccBridge.IsBatchProcessWithoutEditorTests(true, true), Is.False);
            Assert.That(MeshyDccBridge.IsBatchProcessWithoutEditorTests(false, false), Is.False);
            Assert.That(MeshyDccBridge.IsBatchProcessWithoutEditorTests(false, true), Is.False);
        }

        [Test]
        public void TuanjieAiIsOptionalAndRequiresAnExplicitNativeTool()
        {
            var inspected = MeshyDccCommands.Execute("tuanjie_ai.inspect", new JObject());
            Assert.That(inspected["available"], Is.Not.Null);
            Assert.That(inspected["tools"], Is.TypeOf<JArray>());

            Assert.That(
                () => MeshyDccCommands.Execute("tuanjie_ai.execute", new JObject()),
                Throws.TypeOf<InvalidOperationException>()
                    .With.Message.EqualTo("tool_name is required."));
        }

        [Test]
        public void TuanjieAiUsesTheNativeCustomToolRegistry()
        {
            var names = MeshyDccTuanjieAi.DiscoverRegisteredToolNames(typeof(FakeTuanjieBridge));
            CollectionAssert.AreEqual(new[] { "official_tool", "third_party_tool" }, names);

            var descriptions = MeshyDccTuanjieAi.DiscoverRegisteredToolDescriptions(
                typeof(FakeTuanjieBridge),
                names);
            Assert.That((string)descriptions["official_tool"], Is.EqualTo("Official tool guidance"));
            Assert.That(descriptions["third_party_tool"].Type, Is.EqualTo(JTokenType.Null));
        }

        private static class FakeTuanjieBridge
        {
            [AttributeUsage(AttributeTargets.Method)]
            public sealed class CustomToolAttribute : Attribute
            {
                public string Name { get; }
                public string Description { get; }

                public CustomToolAttribute(string name, string description = null)
                {
                    Name = name;
                    Description = description;
                }
            }

            public static string[] GetRegisteredTools()
            {
                return new[] { "third_party_tool", "official_tool" };
            }

            [CustomTool("official_tool", "Official tool guidance")]
            public static object OfficialTool(JObject parameters)
            {
                return parameters;
            }
        }

        private sealed class ThrowingReadStream : MemoryStream
        {
            internal ThrowingReadStream(int length)
                : base(new byte[length], false)
            {
            }

            public override int Read(byte[] buffer, int offset, int count)
            {
                throw new IOException("Deterministic capture read failure.");
            }
        }
    }
}
