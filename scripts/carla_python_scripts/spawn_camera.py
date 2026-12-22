import argparse
import carla
import cv2
import numpy as np
import queue
import time
import os
from collections import deque

### CARLA Connection Defaults
CARLA_HOST = os.getenv("VUG_LOCAL_ADDRESS")
CARLA_PORT = 2000
CARLA_TIMEOUT = 30.0

### CARLA Camera Settings
CAMERA_WIDTH = 1280
CAMERA_HEIGHT = 720
CAMERA_FOV = 70
CAMERA_POSTPROCESS = True
CAMERA_SENSOR_TICK = 0.0

# Maximum number of frames buffered per camera. Older frames are discarded to keep the display responsive
IMAGE_QUEUE_SIZE = 2

### FPS Overlay
# Draw an FPS readout in the corner of each camera window. Off by default; enable at
# startup with --fps, or toggle at runtime with F
SHOW_FPS = False
# Window (seconds) over which FPS is averaged
FPS_AVERAGE_WINDOW = 1.0

### Vehicle Speed Overlay
# Show the vehicle's speed (mph) in the top-right corner of vehicle POV cameras
SHOW_VEHICLE_SPEED = True

### Camera Configurations
# One camera is spawned for every entry in this list
# location: (x,y,z)
# rotation: (pitch, yaw, roll)
# source:
#   "static"     - use location/rotation as given
#   "spectator"  - snapshot the CARLA spectator's current view at startup
#   "pedestrian" - static first-person view from the pedestrian's starting
#                  location (eye height, facing the pedestrian's heading)
#   "vehicle"    - driver's-eye camera attached to a vehicle; it follows the
#                  vehicle as it moves (see Vehicle POV Settings below)
# For "spectator"/"pedestrian"/"vehicle", location/rotation are fallbacks if the
# transform cannot be resolved (the fallback camera is static, not attached).
# TODO: Add, remove, or modify entries to configure your camera
CAMERA_CONFIGS = [
    {
        "name": "Camera 1 - Spectator View (Town10)",
        "source": "static",
        "location": (-49.263493,31.987284,4.743451),
        "rotation": (-20.602409,52.059422,0.0),
    },
    {
        "name": "Camera 2 - Pedestrian POV (Town10)",
        "source": "static",
        # Moved 2 m back (opposite the viewing direction) from (-37.645889,36.214305)
        "location": (-35.696371,35.767786,2.202435),
        "rotation": (-0.835117,167.099457,0.0),
    },
    # Example vehicle POV camera (uncomment to enable):
    {
        "name": "Camera 3 - Vehicle POV (Town10)",
        "source": "vehicle",
        "location": (-49.263493,31.987284,4.743451),
        "rotation": (-20.602409,52.059422,0.0),
    },
]

### Pedestrian POV Settings
# Optional role_name to pick a specific walker; if None, the first walker found is used
PEDESTRIAN_ROLE_NAME = None
# Eye height below the top of the pedestrian's bounding box (m)
PEDESTRIAN_EYE_OFFSET_FROM_TOP = 0.10
# Push the camera slightly forward so it is not inside the pedestrian's head mesh (m)
PEDESTRIAN_FORWARD_OFFSET = 0.30
# Yaw offset relative to the pedestrian's heading (deg). CARLA yaw is clockwise from above,
# so negative = turn left, positive = turn right.
PEDESTRIAN_YAW_OFFSET = -90.0

### Vehicle POV Settings
# Substring of the vehicle's role_name used to pick the vehicle (case-insensitive);
# if None, the first vehicle found is used
VEHICLE_ROLE_NAME = "carma"
# Driver eye position, relative to the vehicle's bounding box (m). Defaults approximate the
# driver's seat of a left-hand-drive sedan (e.g. Lincoln MKZ).
# Forward of the vehicle center (negative = toward the rear). Set far enough forward to sit
# just past the windshield glass so the cabin/windshield mesh doesn't clip into the view.
# Increase if the windshield or A-pillars are still visible; decrease if the hood dominates.
VEHICLE_EYE_FORWARD_OFFSET = 1.0
# Right of the vehicle centerline; negative = left (driver side for left-hand drive)
VEHICLE_EYE_SIDE_OFFSET = -0.37
# Eye height below the roof (top of the bounding box)
VEHICLE_EYE_OFFSET_FROM_TOP = 0.25
# Camera rotation relative to the vehicle heading (pitch, yaw, roll) in degrees
VEHICLE_CAMERA_ROTATION = (0.0, 0.0, 0.0)
# The vehicle (e.g. CARMA's, spawned by carma-carla-integration) can appear after this script
# starts. Wait this long for it before using the static fallback camera (s).
VEHICLE_WAIT_TIMEOUT_S = 120.0
VEHICLE_WAIT_POLL_S = 1.0


def find_pedestrian(world):
    walkers = list(world.get_actors().filter("walker.pedestrian.*"))
    if PEDESTRIAN_ROLE_NAME is not None:
        walkers = [
            w for w in walkers
            if w.attributes.get("role_name") == PEDESTRIAN_ROLE_NAME
        ]
    if not walkers:
        return None
    if len(walkers) > 1:
        print(f"Found {len(walkers)} pedestrians, using actor {walkers[0].id}. "
              "Set PEDESTRIAN_ROLE_NAME to select a specific one.")
    return walkers[0]


def find_vehicle(world):
    vehicles = list(world.get_actors().filter("vehicle.*"))
    if VEHICLE_ROLE_NAME is not None:
        vehicles = [
            v for v in vehicles
            if VEHICLE_ROLE_NAME.lower() in v.attributes.get("role_name", "").lower()
        ]
    if not vehicles:
        return None
    if len(vehicles) > 1:
        print(f"Found {len(vehicles)} vehicles, using actor {vehicles[0].id}. "
              "Set VEHICLE_ROLE_NAME to a more specific substring to select one.")
    return vehicles[0]


def wait_for_vehicle(world):
    """Return the vehicle, polling for up to VEHICLE_WAIT_TIMEOUT_S if it is not spawned yet."""
    vehicle = find_vehicle(world)
    if vehicle is not None:
        return vehicle

    print(f"Waiting up to {VEHICLE_WAIT_TIMEOUT_S:.0f} s for a vehicle "
          f"(role_name containing {VEHICLE_ROLE_NAME!r})...")
    deadline = time.monotonic() + VEHICLE_WAIT_TIMEOUT_S
    while vehicle is None and time.monotonic() < deadline:
        time.sleep(VEHICLE_WAIT_POLL_S)
        vehicle = find_vehicle(world)
    return vehicle


def get_vehicle_pov_transform(world):
    """Driver's-eye transform relative to the vehicle, plus the vehicle to attach to."""
    vehicle = wait_for_vehicle(world)
    if vehicle is None:
        return None, None

    # Transform is relative to the actor origin; bbox.location is the center offset
    bbox = vehicle.bounding_box
    location = carla.Location(
        x=bbox.location.x + VEHICLE_EYE_FORWARD_OFFSET,
        y=bbox.location.y + VEHICLE_EYE_SIDE_OFFSET,
        z=bbox.location.z + bbox.extent.z - VEHICLE_EYE_OFFSET_FROM_TOP,
    )
    rotation = carla.Rotation(
        pitch=VEHICLE_CAMERA_ROTATION[0],
        yaw=VEHICLE_CAMERA_ROTATION[1],
        roll=VEHICLE_CAMERA_ROTATION[2],
    )
    print(f"Vehicle actor {vehicle.id} ({vehicle.type_id}, "
          f"role_name={vehicle.attributes.get('role_name')}) "
          f"at {vehicle.get_transform().location}, "
          f"eye height {location.z - (bbox.location.z - bbox.extent.z):.2f} m")
    return carla.Transform(location, rotation), vehicle


def get_pedestrian_pov_transform(world):
    """Static eye-level transform at the pedestrian's current (starting) position."""
    walker = find_pedestrian(world)
    if walker is None:
        return None

    walker_tf = walker.get_transform()
    bbox = walker.bounding_box
    # Actor location is the bounding box origin; bbox.location is the center offset
    head_top_z = walker_tf.location.z + bbox.location.z + bbox.extent.z
    eye_z = head_top_z - PEDESTRIAN_EYE_OFFSET_FROM_TOP

    rotation = carla.Rotation(
        pitch=0.0,
        yaw=walker_tf.rotation.yaw + PEDESTRIAN_YAW_OFFSET,
        roll=0.0,
    )
    # Offset along the camera's viewing direction so the head mesh doesn't block the view
    forward = rotation.get_forward_vector()
    location = carla.Location(
        x=walker_tf.location.x + forward.x * PEDESTRIAN_FORWARD_OFFSET,
        y=walker_tf.location.y + forward.y * PEDESTRIAN_FORWARD_OFFSET,
        z=eye_z,
    )
    print(f"Pedestrian actor {walker.id} ({walker.type_id}) start: {walker_tf.location}, "
          f"eye height {eye_z - (head_top_z - 2 * bbox.extent.z):.2f} m")
    return carla.Transform(location, rotation)


def resolve_camera_transform(world, config):
    """Return (transform, parent). If parent is not None, transform is relative to it."""
    source = config.get("source", "static")
    transform = None
    parent = None

    if source == "spectator":
        transform = world.get_spectator().get_transform()
    elif source == "pedestrian":
        transform = get_pedestrian_pov_transform(world)
        if transform is None:
            print("Warning: No pedestrian found; using fallback location/rotation.")
    elif source == "vehicle":
        transform, parent = get_vehicle_pov_transform(world)
        if transform is None:
            print("Warning: No vehicle found; using fallback location/rotation.")

    if transform is None:
        location = carla.Location(*config["location"])
        rotation = carla.Rotation(
            pitch=config["rotation"][0],
            yaw=config["rotation"][1],
            roll=config["rotation"][2],
        )
        transform = carla.Transform(location, rotation)

    return transform, parent

### Image Callback
def make_image_callback(image_queue):
    """
    Create an independent callback for a camera's image queue.

    CARLA invokes this asynchronously. OpenCV GUI operations are intentionally kept out of this callback.
    """

    def on_image(image):
        try:
            # Discard an older frame if the queue is full
            if image_queue.full():
                try:
                    image_queue.get_nowait()
                except queue.Empty:
                    pass

            image_queue.put_nowait(image)

        except queue.Full:
            pass

    return on_image


### FPS Overlay
def update_fps(camera_state, now):
    """Record a displayed frame and return the average FPS over FPS_AVERAGE_WINDOW."""
    times = camera_state["frame_times"]
    times.append(now)
    while times and now - times[0] > FPS_AVERAGE_WINDOW:
        times.popleft()
    if len(times) < 2:
        return 0.0
    return (len(times) - 1) / (times[-1] - times[0])


def draw_fps(frame, fps, sim_frame):
    """Draw a MangoHud-style FPS box in the top-left corner of the frame."""
    # Scale text with image height so it stays readable at any resolution
    scale = max(frame.shape[0] / 1080.0, 0.4)
    font = cv2.FONT_HERSHEY_SIMPLEX
    lines = [(f"FPS {fps:5.1f}", 1.2 * scale), (f"Frame {sim_frame}", 0.7 * scale)]
    thickness = max(int(2 * scale), 1)
    pad = int(12 * scale)

    sizes = [cv2.getTextSize(text, font, s, thickness)[0] for text, s in lines]
    box_w = max(w for w, _ in sizes) + 2 * pad
    box_h = sum(h for _, h in sizes) + pad * (len(lines) + 1)

    # Semi-transparent dark background
    roi = frame[0:box_h, 0:box_w]
    roi[:] = (roi * 0.4).astype(np.uint8)

    # FPS color: green >= 25, yellow >= 15, red below
    fps_color = (0, 255, 0) if fps >= 25 else (0, 255, 255) if fps >= 15 else (0, 0, 255)
    y = 0
    for (text, s), (_, h), color in zip(lines, sizes, [fps_color, (255, 255, 255)]):
        y += pad + h
        cv2.putText(frame, text, (pad, y), font, s, color, thickness, cv2.LINE_AA)


### Vehicle Speed Overlay
MPS_TO_MPH = 2.236936


def draw_speed(frame, mph):
    """Draw the vehicle speed in mph in the top-right corner of the frame."""
    scale = max(frame.shape[0] / 1080.0, 0.4)
    font = cv2.FONT_HERSHEY_SIMPLEX
    text = f"{mph:3.0f} mph"
    font_scale = 2.8 * scale
    thickness = max(int(6 * scale), 2)
    pad = int(18 * scale)

    (w, h), _ = cv2.getTextSize(text, font, font_scale, thickness)
    x0 = frame.shape[1] - w - 2 * pad
    roi = frame[0:h + 2 * pad, x0:]
    roi[:] = (roi * 0.4).astype(np.uint8)
    cv2.putText(frame, text, (x0 + pad, h + pad), font, font_scale,
                (255, 255, 255), thickness, cv2.LINE_AA)


def parse_args():
    parser = argparse.ArgumentParser(description="Spawn CARLA cameras and display their feeds.")
    parser.add_argument(
        "--fps",
        action="store_true",
        default=SHOW_FPS,
        help="show the FPS overlay on startup (toggle at runtime with F)",
    )
    parser.add_argument(
        "--ids",
        type=int,
        nargs="+",
        default=None,
        metavar="ID",
        help="select camera configuration IDs (1-based); defaults to all cameras",
    )
    return parser.parse_args()


def main():
    args = parse_args()

    if not CARLA_HOST:
        raise RuntimeError(
            "Environment variable VUG_LOCAL_ADDRESS is not set."
            "Set it to the CARLA server hostname or IP address."
        )

    if not CAMERA_CONFIGS:
        raise RuntimeError(
            "CAMERA_CONFIGS is empty. Configure at least one camera."
        )

    if args.ids is not None:
        invalid_ids = [
            camera_id for camera_id in args.ids
            if camera_id < 1 or camera_id > len(CAMERA_CONFIGS)
        ]
        if invalid_ids:
            raise ValueError(
                f"Invalid camera ID(s): {invalid_ids}. "
                f"Valid IDs are 1-{len(CAMERA_CONFIGS)}."
            )

        selected_ids = set(args.ids)
        camera_configs = [
            config for camera_id, config in enumerate(CAMERA_CONFIGS, start=1)
            if camera_id in selected_ids
        ]
    else:
        camera_configs = CAMERA_CONFIGS

    client = carla.Client(CARLA_HOST, CARLA_PORT)
    client.set_timeout(CARLA_TIMEOUT)

    world = None

    for attempt in range(10):
        try:
            print(f"Connecting to CARLA ({attempt + 1}/10)...")

            world = client.get_world()

            print("Successfully connected to CARLA world!")
            break

        except RuntimeError as e:
            print(f"CARLA connection failed: {e}")
            time.sleep(5)

    if world is None:
        raise RuntimeError("Unable to retrieve CARLA world after 10 attempts.")

    print(f"Connected to CARLA at {CARLA_HOST}:{CARLA_PORT}")
    print(f"Map: {world.get_map().name}")
    print(f"Configured cameras: {len(CAMERA_CONFIGS)}")
    print(f"Selected cameras: {len(camera_configs)}")

    # Prepare Camera Blueprint
    blueprint_library = world.get_blueprint_library()
    camera_bp = blueprint_library.find("sensor.camera.rgb")

    camera_bp.set_attribute("image_size_x", str(CAMERA_WIDTH))
    camera_bp.set_attribute("image_size_y", str(CAMERA_HEIGHT))
    camera_bp.set_attribute("fov", str(CAMERA_FOV))
    camera_bp.set_attribute("enable_postprocess_effects", str(CAMERA_POSTPROCESS))
    camera_bp.set_attribute("sensor_tick", str(CAMERA_SENSOR_TICK))

    # Camera State
    cameras = []
    tick_callback_id = None
    try:
        # Resolve every camera first: a vehicle POV camera may wait for its vehicle, and
        # already-spawned cameras would show frozen windows meanwhile
        resolved = [resolve_camera_transform(world, config) for config in camera_configs]

        #Spawn Cameras
        for config, (transform, parent) in zip(camera_configs, resolved):
            camera_name = config["name"]

            image_queue = queue.Queue(maxsize=IMAGE_QUEUE_SIZE)
            
            print(f"\nSpawning {camera_name}...")
            if parent is not None:
                camera = world.spawn_actor(
                    camera_bp,
                    transform,
                    attach_to=parent,
                    attachment_type=carla.AttachmentType.Rigid,
                )
                print(f"\tAttached to actor {parent.id}")
            else:
                camera = world.spawn_actor(camera_bp, transform)
            camera_state = {
                "name": camera_name,
                "window_name": camera_name,
                "actor": camera,
                "image_queue": image_queue,
                "image_count": 0,
                "last_image_time": time.monotonic(),
                "last_warning_time": 0.0,
                "frame_times": deque(),
                # Vehicle whose speed is shown on this camera (vehicle POV cameras only)
                "speed_actor_id": (
                    parent.id
                    if SHOW_VEHICLE_SPEED and parent is not None and parent.type_id.startswith("vehicle.")
                    else None
                ),
            }
            cameras.append(camera_state)
            print(f"\tActor ID: {camera.id}")
            print(f"\tLocation: {camera.get_location()}")
            print(f"\tRotation: {camera.get_transform().rotation}")

            camera.listen(make_image_callback(image_queue))

            # Create OpenCV Window
            cv2.namedWindow(
                camera_state["window_name"],
                cv2.WINDOW_NORMAL
            )

        print(f"\nSuccessfully spawned {len(cameras)} camera(s).")
        print("Waiting for camera images...")
        print("Press Q or ESC to exit, F to toggle the FPS overlay.\n")

        show_fps = args.fps

        # Track vehicle speeds from each world tick's snapshot (no extra server calls per frame)
        speed_actor_ids = {c["speed_actor_id"] for c in cameras if c["speed_actor_id"] is not None}
        vehicle_speeds = {}

        def on_world_tick(snapshot):
            for actor_id in speed_actor_ids:
                actor_snapshot = snapshot.find(actor_id)
                if actor_snapshot is not None:
                    v = actor_snapshot.get_velocity()
                    vehicle_speeds[actor_id] = (v.x * v.x + v.y * v.y + v.z * v.z) ** 0.5

        if speed_actor_ids:
            tick_callback_id = world.on_tick(on_world_tick)

        # Video Streaming Loop
        while True:
            current_time = time.monotonic()
            for camera_state in cameras:
                image_queue = camera_state["image_queue"]
                latest_image = None

                # Retrieve the newest available frame, draining older frames to minimize latency
                while True:
                    try:
                        latest_image = image_queue.get_nowait()
                    except queue.Empty:
                        break

                if latest_image is not None:
                    image = latest_image
                    # CARLA camera data is BGRA, first three channels are BGR, expected by OpenCV
                    array = np.frombuffer(
                        image.raw_data,
                        dtype=np.uint8
                    ).reshape(
                        (image.height, image.width, 4)
                    )

                    frame = array[:,:,:3].copy()

                    fps = update_fps(camera_state, current_time)
                    if show_fps:
                        draw_fps(frame, fps, image.frame)

                    speed_actor_id = camera_state["speed_actor_id"]
                    if speed_actor_id in vehicle_speeds:
                        draw_speed(frame, vehicle_speeds[speed_actor_id] * MPS_TO_MPH)

                    cv2.imshow(
                        camera_state["window_name"],
                        frame
                    )

                    camera_state["image_count"] += 1
                    camera_state["last_image_time"] = current_time

                    image_count = camera_state["image_count"]

                    if image_count == 1:
                        print(
                            f"[{camera_state['name']}] "
                            f"First image received! "
                            f"Frame={image.frame}, "
                            f"Resolution="
                            f"{image.width}x{image.height}"
                        )

                    if image_count % 100 == 0:
                        print(
                            f"[{camera_state['name']}] "
                            f"Received {image_count} images."
                        )

                elif (current_time - camera_state["last_image_time"] > 5.0) and (current_time - camera_state["last_warning_time"] > 5.0):
                    print(
                        f"[{camera_state['name']}] "
                        "Still waiting for camera images. "
                        "Check the camera configuration and "
                        "whether the CARLA simulation is advancing."
                    )

                    camera_state["last_warning_time"] = current_time
            
            # Process GUI events on the main thread.
            key = cv2.waitKey(1) & 0xFF

            if key == ord("q") or key == 27: #ESC
                print("\nExit requested.")
                break
            if key == ord("f"):
                show_fps = not show_fps
    except Exception as exc:
        print(f"Error: {exc}")
        raise

    finally:
        # Cleanup
        if tick_callback_id is not None:
            try:
                world.remove_on_tick(tick_callback_id)
            except Exception as e:
                print(f"Warning: Could not remove world tick callback: {e}")

        print("\nCleaning up cameras...")
        for camera_state in cameras:
            camera = camera_state["actor"]

            try:
                if camera.is_alive:
                    camera.stop()
            except Exception as e:
                print(f"Warning: Could not stop {camera_state['name']}: {e}")

            try:
                if camera.is_alive:
                    camera.destroy()
                    print(f"Destroyed {camera_state['name']}.")
            except Exception as e:
                print(f"Warning: Could not destroy {camera_state['name']}: {e}")

        cv2.destroyAllWindows()

        print("Camera cleanup complete")

if __name__ == "__main__":
    main()