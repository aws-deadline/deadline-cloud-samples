# Physical AI samples

Samples for robotics, simulation, and embodied-AI workloads on
[AWS Deadline Cloud](https://aws.amazon.com/deadline-cloud/). Each sample is stored in its category
directory. This page indexes them in one place.

## Physical AI index

This table is the complete index of physical AI samples in this repository.

| Sample | Type | What it demonstrates | Start here when |
|---|---|---|---|
| [Isaac Sim Replicator synthetic data](../job_bundles/isaacsim_replicator_sdg/) | Job bundle | Domain-randomized perception data from Isaac Sim Replicator, sharded across workers with deterministic seeding and a verified merge | You need labelled synthetic images to train a perception model |
| [Infinigen scene generation](../job_bundles/infinigen_scene_gen/) | Job bundle | Procedural indoor and outdoor scene generation on GPU workers | You need synthetic photorealistic datasets |
| [Gaussian Splatting pipeline](../job_bundles/gsplat_pipeline/) | Job bundle | Video-frame extraction, structure from motion, GPU training, and point-cloud output | You need a multi-step 3D reconstruction workflow |
| [CARLA autonomous-driving simulation](../job_bundles/autonomous_driving_carla/) | Job bundle | GPU container simulation, parameter sweeps, and multi-sensor capture | You want to distribute autonomous-driving scenarios |
| [MuJoCo hand sweep](../containers/mujoco/) | Container | Running a MuJoCo physics sweep from an Amazon ECR image through the Docker queue environment, with no Docker commands in the job | You want to run simulation workloads in containers on a service-managed fleet |
| [MuJoCo 4.0 feature sweeps](../containers/mujoco-4/) | Container | Two MuJoCo 4.0 sweeps from one image, elasto-plastic yield and speculative contacts, each run as parallel tasks on CPU or GPU fleets | You want to run MuJoCo 4.0 simulations, or run more than one job bundle against one container image |
| [MuJoCo sim-to-policy](../job_bundles/mujoco_sim_to_policy/) | Job bundle | Simulation data generation, policy training, and rendered evaluation | You need a multi-step robotics ML workflow |
| [Isaac Lab Newton RL sweep](../job_bundles/isaaclab_newton_rl_sweep/) | Job bundle | Reinforcement learning hyperparameter sweep in the Isaac Lab 3.0 conda package, run in parallel across GPU workers, then ranked | You want a declared parameter space instead of a hand-rolled grid for GPU robot learning |
| [LIBERO policy evaluation](../containers/libero/) | Container | Evaluating a LeRobot policy on the LIBERO benchmark across GPU workers, with a scorecard and success gate | You want to run robot-policy evaluations or compare checkpoints in parallel on GPUs |
| [Isaac Sim submitter (preview)](../job_bundles/custom_submitters/isaac_sim/) | Custom submitter | An app and Isaac Sim extension that submit job bundles prefilled from the open stage, download outputs, replay robot trajectories, and compare eval results | You run robotics jobs from Isaac Sim |
| [Quest 3 capture to policy](../job_bundles/custom_submitters/isaac_sim/examples/quest3_to_policy/) | Job bundle | One job from Meta Quest 3 hand-tracking takes to a fine-tuned NVIDIA Isaac GR00T N1.7 policy: retargeting, synthetic and recovery data, training, and evaluation in Isaac Sim | You want an end-to-end human demonstration to robot policy pipeline |
| [`strands-robots` 0.5.3](../conda_recipes/strands-robots-0.5.3/) | Conda recipe | Packaging `strands-robots` with MuJoCo, LeRobot and the so100 model | You run MuJoCo robotics simulation or policy training jobs |
| [Infinigen 1.19.0](../conda_recipes/infinigen-1.19.0/) | Conda recipe | Packaging the procedural scene generator and dependencies | You generate synthetic indoor or outdoor scenes |
