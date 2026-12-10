"""
Solve a Flatland environment with ASP encodings and simulate the plan.

Run as `flaspland solve ENV ENCODING [ENCODING ...]`; see `flaspland solve -h`.
"""

# standard packages
import sys
import warnings
import os
import time
import pickle
import tempfile
from argparse import ArgumentParser, Namespace
from pathlib import Path

# custom modules
from .modules.api import FlatlandPlan
from .modules.convert import convert_malfunctions_to_clingo, convert_formers_to_clingo, convert_futures_to_clingo

# clingo
from clingo.application import clingo_main

# rendering visualizations
from flatland.envs.rail_env import RailEnvActions
from flatland.envs.step_utils.states import TrainState
from flatland.utils.rendertools import RenderTool
import imageio.v2 as imageio
from PIL import Image, ImageDraw, ImageFont

FONT = Path(__file__).resolve().parent / "modules" / "LiberationMono-Regular.ttf"


class MalfunctionManager():
    def __init__(self, num_agents):
        self.num_agents = num_agents
        self.malfunctions = []

    def get(self) -> list:
        """ get the list of malfunctions """
        return(self.malfunctions)

    def deduct(self) -> None:
        """ decrease the duration of each malfunction by one and delete expired malfunctions """
        malfunctions_to_remove = []
        for i, malf in enumerate(self.malfunctions):
            self.malfunctions[i] = (self.malfunctions[i][0], self.malfunctions[i][1] - 1)
            if self.malfunctions[i][1] == 0:
                malfunctions_to_remove.append(i)
        
        # delete expired malfunctions
        for i in sorted(malfunctions_to_remove, reverse=True):
            del self.malfunctions[i]

    def check(self, info) -> set:
        """ check current state of the env for new malfunctions """
        malfunctioning_info = info['malfunction']
        malfunctioning_trains = {train for train, duration in malfunctioning_info.items() if duration > 0}
        existing = {malf[0] for malf in self.malfunctions}
        new = malfunctioning_trains.difference(existing)

        # add new ones to malfunctions
        for train in new:
            self.malfunctions.append((train, malfunctioning_info[train]))

        return(new)


def check_plan(action_list, when) -> list:
    """ stop with a clear message if clingo did not produce a plan """
    if action_list is None:
        raise SystemExit(f"No plan found {when}: see the clingo output above (e.g. UNSATISFIABLE, or an error in an encoding).")
    return(action_list)


class SimulationManager():
    def __init__(self,env,encodings,clingo_args=()):
        self.env = env
        self.encodings = encodings
        self.clingo_args = list(clingo_args)

    def build_actions(self) -> list:
        """ create initial list of actions """
        # pass env, encodings
        app = FlatlandPlan(self.env, None)
        clingo_main(app, self.encodings + self.clingo_args)
        return(check_plan(app.action_list, "for the initial plan"))

    def provide_context(self, actions, timestep, malfunctions) -> str:
        """ provide additional facts when updating list """
        # actions that have already been executed
        # wait actions that are enforced because of malfunctions
        # future actions that were previously planned
        past = convert_formers_to_clingo(actions[:timestep])
        present = convert_malfunctions_to_clingo(malfunctions, timestep)
        future = convert_futures_to_clingo(actions[timestep:])
        return(past + present + future)

    def update_actions(self, context) -> list:
        """ update list of actions following malfunction """
        # pass env, encodings, context
        app = FlatlandPlan(self.env, context)
        clingo_main(app, self.encodings + self.clingo_args)
        return(check_plan(app.action_list, "while replanning after a malfunction"))


class OutputLogManager():
    def __init__(self) -> None:
        self.logs = []

    def add(self,info) -> None:
        """ add info from a timestep to the log """
        self.logs.append(info)

    def save(self,directory) -> None:
        """ save output log to local drive """
        with open(os.path.join(directory, "paths.csv"), "w") as f:
            f.write("agent;timestep;position;direction;status;given_command;result\n")
            for log in self.logs:
                f.write(log)

def is_invalid_action(env, agent, action) -> bool:
    """ before env.step(): is this a movement the track does not allow from the agent's current (or starting) cell? """
    if not RailEnvActions.is_moving_action(action) or agent.state == TrainState.DONE:
        return(False)
    configuration = agent.current_configuration or agent.initial_configuration
    return(env.rail.apply_action_independent(action, configuration) is None)


def get_result(env, a, before, action, invalid, new_malfs) -> str:
    """
    after env.step(): what the action at this timestep led to, comma-separated (empty if nothing notable)
      invalid_action - the track does not allow this movement here (the train is stopped)
      turn_ignored   - a turn was given, but the train went on without turning (Flatland treats it as move_forward)
      deadlocked     - head-on with another train (each wants the other's cell)
      blocked        - wanted to enter a cell, but another train holds it or won the conflict for it
      malfunction    - a malfunction started this step
      finished       - reached its target this step
    """
    agent = env.agents[a]
    state_before, configuration_before = before
    results = []
    if invalid:
        results.append('invalid_action')
    turns = {RailEnvActions.MOVE_LEFT: -1, RailEnvActions.MOVE_RIGHT: 1}
    after = agent.current_configuration
    if action in turns and configuration_before is not None and after is not None and after[0] != configuration_before[0]:
        if after[1] != (configuration_before[1] + turns[action]) % 4:
            results.append('turn_ignored')
    if a in env.motion_check.deadlocked:
        results.append('deadlocked')
    elif a in env.motion_check.stopped:
        # motion_check also lists agents that did not try to move; only report the ones that did
        data = env.temp_transition_data[a]
        if data.current_resource != env.resource_map.get_resource(data.new_configuration):
            results.append('blocked')
    if a in new_malfs:
        results.append('malfunction')
    if agent.state == TrainState.DONE and state_before != TrainState.DONE:
        results.append('finished')
    return(','.join(results))


def render_frame(env_renderer, filename, label) -> None:
    """ render the current state of the env to filename, with the timestep label in the corner """
    env_renderer.render_env(show=True, show_observations=False, show_predictions=False)
    env_renderer.gl.save_image(filename)
    env_renderer.reset()

    # add red numbers in the corner
    with Image.open(filename) as img:
        draw = ImageDraw.Draw(img)
        padding = 10
        font_size = int(min(img.width, img.height) * 0.10)
        try:
            font = ImageFont.truetype(str(FONT), font_size)
        except IOError:
            font = ImageFont.load_default()

        # prepare text
        text = f"{label}"
        size = font.getbbox(text)
        text_width = size[2]-size[0]
        text_position = (img.width - text_width - padding, padding)

        # draw text borders
        x, y = text_position
        border_color = "black"
        for dx, dy in [(-1, 0), (1, 0), (0, -1), (0, 1), (-1, -1), (-1, 1), (1, -1), (1, 1)]:
            draw.text((x + dx, y + dy), text, fill=border_color, font=font)

        # draw text
        draw.text(text_position, text, fill="red", font=font)
        img.save(filename)


def get_position_and_direction(agent) -> tuple:
    """ get an agent's position and direction; position is None while the agent is off the map """
    if agent.current_configuration is not None:
        return(agent.current_configuration)
    # off the map: use the arrival direction if done, otherwise the starting direction
    if agent.target_configuration is not None:
        return(None, agent.target_configuration[1])
    return(None, agent.initial_configuration[1])


def get_args(argv=None):
    """ capture command line inputs; everything after `--` is passed on to clingo """
    argv = sys.argv[1:] if argv is None else list(argv)
    clingo_args = []
    if '--' in argv:
        split = argv.index('--')
        argv, clingo_args = argv[:split], argv[split+1:]

    parser = ArgumentParser(
        prog='flaspland solve',
        description='Solve a Flatland environment with your encodings and simulate the plan. '
                    'Results are saved to output/<date>_<time>/ in the current folder.',
        epilog="Options after '--' are passed on to clingo, e.g. 'flaspland solve env.pkl main.lp -- -t 4'.")
    parser.add_argument('env', type=str, help='the Flatland environment, a .pkl file created by flaspland build')
    parser.add_argument('encodings', type=str, nargs='+', help='one or more encodings (.lp) to load into clingo, e.g. a single file of #include statements')
    parser.add_argument('--time-limit', type=int, metavar='SECONDS', help='stop each clingo call after SECONDS and use the best plan found so far')
    parser.add_argument('--no-render', action='store_true', help='if included, run the Flatland simulation but do not render a GIF')
    args = parser.parse_args(argv)

    if args.time_limit is not None:
        clingo_args.append(f'--time-limit={args.time_limit}')
    args.clingo_args = clingo_args
    return(args)


def create_output_dir() -> str:
    """ create a new folder output/<date>_<time> in the current folder """
    stamp = time.strftime("%Y-%m-%d_%H-%M-%S")
    path = os.path.join("output", stamp)
    number = 1
    while os.path.exists(path):
        number += 1
        path = os.path.join("output", f"{stamp}_{number}")
    os.makedirs(path)
    return(path)


def main(argv=None) -> int:
    args: Namespace = get_args(argv)
    if not os.path.isfile(args.env):
        raise SystemExit(f"Environment not found: {args.env}")
    with open(args.env, "rb") as f:
        try:
            env = pickle.load(f)
        except (ModuleNotFoundError, AttributeError) as e:
            raise SystemExit(f"Could not load '{args.env}' ({e}). It was probably created with a different version of flatland; regenerate it with 'flaspland build'.")
    no_render = args.no_render

    # create manager objects
    mal = MalfunctionManager(env.get_num_agents())
    sim = SimulationManager(env, args.encodings, args.clingo_args)
    log = OutputLogManager()

    # envrionment rendering
    env_renderer = None
    if not no_render:
        env_renderer = RenderTool(env, gl="PILSVG")
        env_renderer.reset()
        images = []

    # temporary directory for the rendered frames
    frames = tempfile.TemporaryDirectory()
    action_map = {RailEnvActions.MOVE_LEFT:'move_left', RailEnvActions.MOVE_FORWARD:'move_forward', RailEnvActions.MOVE_RIGHT:'move_right', RailEnvActions.STOP_MOVING:'wait'}
    state_map = {0:'waiting', 1:'ready to depart', 2:'malfunction (off map)', 3:'moving', 4:'stopped', 5:'malfunction (on map)', 6:'done'}
    dir_map = {0:'n', 1:'e', 2:'s', 3:'w'}

    actions = sim.build_actions()

    # frame 0 shows the state before the first action, matching timestep 0 in the plan and the log
    if env_renderer is not None:
        filename = os.path.join(frames.name, 'flatland_frame_{:04d}.png'.format(0))
        render_frame(env_renderer, filename, 0)
        images.append(imageio.imread(filename))

    timestep = 0
    while len(actions) > timestep:
        # state at this timestep, before the action is applied
        rows = {}
        for a in actions[timestep]:
            agent = env.agents[a]
            position, direction = get_position_and_direction(agent)
            invalid = is_invalid_action(env, agent, actions[timestep][a])
            rows[a] = (f'{a};{timestep};{position};{dir_map[direction]};{state_map[agent.state]};{action_map[actions[timestep][a]]}', (agent.state, agent.current_configuration), invalid)

        _, _, done, info = env.step(actions[timestep])

        # check for new malfunctions
        new_malfs = mal.check(info)

        # add to the log, with what the action led to
        for a, (row, before, invalid) in rows.items():
            log.add(f'{row};{get_result(env, a, before, actions[timestep][a], invalid, new_malfs)}\n')

        # render the state after the action, i.e. the state at timestep + 1
        if env_renderer is not None:
            filename = os.path.join(frames.name, 'flatland_frame_{:04d}.png'.format(timestep + 1))
            render_frame(env_renderer, filename, timestep + 1)
            images.append(imageio.imread(filename))

        # end if simulation is finished
        if done['__all__'] and timestep < len(actions)-1:
            warnings.warn('Simulation has reached its end before actions list has been exhausted.')
            break

        if len(new_malfs) > 0:
            context = sim.provide_context(actions, timestep, mal.get())
            actions = sim.update_actions(context)

        mal.deduct() #??? where in the loop should this go - before context?

        timestep = timestep + 1

    frames.cleanup()

    # create a new folder for the gif and output log
    output_dir = create_output_dir()

    # combine images into gif
    if not no_render:
        imageio.mimsave(os.path.join(output_dir, "animation.gif"), images, format='GIF', loop=0, duration=240)

    # save output log
    log.save(output_dir)
    print(f"flaspland: results saved to {output_dir}")
    return(0)


if __name__ == "__main__":
    sys.exit(main())
